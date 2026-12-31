"""TRL section — ONE transcript locator (OPEN-ISSUES #2 / review B1).

Six readers derived "the session's transcript" differently: only resolve, recency and the
revive followed the roll chain; the send verifier, the title-drift monitor, the registry
phantom check, the error time-gate and the dormant classifier asked the STORED uuid's file in
the DEFAULT account tree. After a roll the verifier read a dead file (a delivered message could
be re-typed); a rolled dormant session whose old file was pruned listed as "broken"; every
codex registry entry was a "phantom"; and a non-default account on a box where
`~/.claude-<x>/projects` is a real directory was "missing" everywhere.

`transcripts.locate(cfg, mapping)` is now the one answer, and `find_transcript` with no root
searches every account root. The dummy engine can ROLL (DUMMY_ROLL_AFTER) so the live case is
pinned against a real pane, not a static fixture.
"""

import json
import os

import pytest
from conftest import wait_for
from test_chain import write_chain
from test_snd import FAST_ENV, arrivals, spawn_ready

from cct import fleet, monitor, registry
from cct import transcripts as T


def _real_account_root(iso, x):
    """A non-default account whose projects tree is a REAL directory (the host-b shape), not
    the symlink `setup_account` makes (the host-a shape)."""
    home = iso.claude_dir + "-" + x
    root = os.path.join(home, "projects")
    os.makedirs(root, exist_ok=True)
    return root


def _seed_in(root, cwd, uuid):
    d = os.path.join(root, T.encode(cwd))
    os.makedirs(d, exist_ok=True)
    p = os.path.join(d, uuid + ".jsonl")
    with open(p, "w") as fh:
        fh.write(json.dumps({"type": "session-start", "cwd": cwd, "sessionId": uuid}) + "\n")
    return p


# ── TRL-01 every account root, default first ───────────────────────────────
def test_trl_01_find_transcript_searches_every_account_root_default_first(iso):
    cfg = iso.cfg
    iso.setup_account("b")  # projects SYMLINKED to the default tree: the host-a shape
    real = _real_account_root(iso, "c")  # a real tree: the host-b shape
    roots = T.account_roots(cfg)
    assert roots[0] == os.path.realpath(cfg.projects_dir)
    assert os.path.realpath(real) in roots
    assert len(roots) == 2  # the symlinked b tree is the default tree, deduped
    u = "cccccccc-cccc-4ccc-8ccc-cccccccccccc"
    p = _seed_in(real, iso.agent_root, u)
    assert T.find_transcript(cfg, u) == p  # found with NO root named
    assert T.find_transcript(cfg, u, root=cfg.projects_dir) is None  # a named root is exact
    d = _seed_in(cfg.projects_dir, iso.agent_root, u)
    assert T.find_transcript(cfg, u) == d  # the default tree wins when both hold it
    assert T.find_transcript(cfg, "no-such-uuid") is None


def test_trl_01b_the_other_roots_get_their_own_index_past_the_threshold(iso):
    cfg = iso.cfg
    real = _real_account_root(iso, "d")
    u = "dddddddd-dddd-4ddd-8ddd-dddddddddddd"
    p = _seed_in(real, iso.agent_root, u)
    T.invalidate_path_index()
    for _ in range(T._INDEX_AFTER + 1):
        assert T.find_transcript(cfg, u) == p
    assert os.path.realpath(real) in T._index.others  # built, keyed by the real root
    assert T._index.others[os.path.realpath(real)][u] == p
    # a file created AFTER the index snapshot still resolves (glob fallthrough), and a file
    # deleted since does not resolve off the stale entry
    u2 = "dddddddd-dddd-4ddd-8ddd-ddddddddddd2"
    p2 = _seed_in(real, iso.agent_root, u2)
    assert T.find_transcript(cfg, u2) == p2
    os.unlink(p)
    assert T.find_transcript(cfg, u) is None
    T.invalidate_path_index()
    assert T._index.others == {}


# ── TRL-02 the locator's ladder ────────────────────────────────────────────
def test_trl_02_locate_follows_the_chain_and_knows_each_engine_s_store(iso):
    cfg = iso.cfg
    a, b = write_chain(iso, 1, 1)
    assert T.locate(cfg, {"uuid": a}) == iso.transcript_path(iso.agent_root, b)
    assert T.locate(cfg, {"uuid": b}) == iso.transcript_path(iso.agent_root, b)
    assert T.locate(cfg, {"uuid": ""}) is None and T.locate(cfg, None) is None
    # the terminal's file pruned: the stored uuid's file still names the session
    c, d = write_chain(iso, 1, 1)
    os.unlink(iso.transcript_path(iso.agent_root, d))
    assert T.locate(cfg, {"uuid": c}) == iso.transcript_path(iso.agent_root, c)
    # codex: the uuid is in the rollout FILENAME, under its own store
    cx = "e1e1e1e1-e1e1-4e1e-8e1e-e1e1e1e1e1e1"
    rd = os.path.join(cfg.codex_dir, "sessions", "2026", "11", "03")
    os.makedirs(rd, exist_ok=True)
    rp = os.path.join(rd, f"rollout-2026-11-03T10-00-00-{cx}.jsonl")
    open(rp, "w").close()
    assert T.locate(cfg, {"uuid": cx, "engine": "codex"}) == rp
    assert T.locate(cfg, {"uuid": "missing", "engine": "codex"}) is None
    # opencode: a bare uuid (no resolved row) is never looked up; an unknown engine has no store
    assert T.locate(cfg, {"uuid": a, "engine": "opencode"}) is None
    assert not T.has_store("agy") and T.has_store("claude") and T.has_store("codex")


# ── TRL-03 the readers that drifted now agree ──────────────────────────────
def test_trl_03_classify_dormant_is_engine_and_chain_aware(iso):
    cfg = iso.cfg
    a, b = write_chain(iso, 1, 1)  # the mapping keeps the SPAWN uuid `a`; the session lives in `b`
    cx = "f2f2f2f2-f2f2-4f2f-8f2f-f2f2f2f2f2f2"
    rd = os.path.join(cfg.codex_dir, "sessions", "2026", "11", "03")
    os.makedirs(rd, exist_ok=True)
    open(os.path.join(rd, f"rollout-x-{cx}.jsonl"), "w").close()
    scan = {
        "rolled": {"uuid": a, "cwd": iso.agent_root},
        "codex-ok": {"uuid": cx, "cwd": iso.agent_root, "engine": "codex"},
        "oc": {"uuid": "whatever", "cwd": iso.agent_root, "engine": "opencode"},
        "gone": {"uuid": "99999999-9999-4999-8999-999999999999", "cwd": iso.agent_root},
    }
    dormant, broken, _paneless = fleet.classify_dormant(cfg, scan, set())
    assert {e["name"] for e in dormant} == {"rolled", "codex-ok"}  # resumable, both
    # the rolled row's recency is the TERMINAL file's, not the dead pre-roll file's
    rolled = next(e for e in dormant if e["name"] == "rolled")
    assert rolled["mtime"] == T.last_activity_epoch(iso.transcript_path(iso.agent_root, b))
    assert rolled["mtime"] != T.last_activity_epoch(iso.transcript_path(iso.agent_root, a))
    assert {e["name"]: e["reason"] for e in broken} == {"oc": "no-store", "gone": "missing"}


def test_trl_03b_monitor_title_and_registry_phantom_read_the_same_locator(iso, tmp_path):
    cfg = iso.cfg
    a, b = write_chain(iso, 1, 1)
    with open(iso.transcript_path(iso.agent_root, b), "a") as fh:
        fh.write(json.dumps({"type": "custom-title", "customTitle": "after-roll"}) + "\n")
    assert monitor._latest_title(cfg, {"uuid": a}) == "after-roll"  # terminal file's title
    assert monitor._latest_title(cfg, {"uuid": ""}) == ""
    # registry: a codex entry with a rollout is NOT a phantom; one without a store is never
    # judged; a claude uuid with no file still is
    cx = "a3a3a3a3-a3a3-4a3a-8a3a-a3a3a3a3a3a3"
    rd = os.path.join(cfg.codex_dir, "sessions", "2026", "11", "03")
    os.makedirs(rd, exist_ok=True)
    open(os.path.join(rd, f"rollout-x-{cx}.jsonl"), "w").close()
    repo = iso.repo("trl")
    for name, eng, u in (
        ("cx-agent", "codex", cx),
        ("oc-agent", "opencode", "x"),
        ("cl-agent", "claude", "deadbeef-dead-4ead-8ead-deadbeefdead"),
    ):
        iso.write_mapping(iso.name(name), uuid=u, engine=eng, cwd=repo)
        registry.upsert(cfg, repo, iso.name(name), session_id=u, engine=eng)
    assert registry.heal_from_mapping(cfg, iso.name("cx-agent")) == []
    assert registry.heal_from_mapping(cfg, iso.name("oc-agent")) == []
    assert registry.heal_from_mapping(cfg, iso.name("cl-agent")) != []  # a real phantom


# ── TRL-04 the live case: a send after a roll verifies on the terminal file ─
@pytest.mark.integration
def test_trl_04_a_send_after_a_roll_is_confirmed_on_the_terminal_file(iso):
    """The dummy rolls after its first real turn. The second send's payload lands in the NEW
    file; a verifier still reading the stored uuid's (now dead) file would never see it and
    report rc 5 -- and a retry would type it twice."""
    name, uuid = spawn_ready(iso, "roll", DUMMY_ROLL_AFTER="1")
    r = iso.run("send", name, "first turn", env=FAST_ENV, check=0)
    jf0 = iso.transcript_path(iso.agent_root, uuid)
    wait_for(lambda: T.continued_in(jf0) is not None, desc="the dummy rolled")
    new = T.continued_in(jf0)
    assert new and new != uuid
    r = iso.run("send", name, "after the roll", env=FAST_ENV, check=None)
    assert r.returncode == 0, r.stderr  # CONFIRMED, on the terminal file
    assert "after the roll" in open(iso.transcript_path(iso.agent_root, new)).read()
    assert "after the roll" not in open(jf0).read()
    assert len(arrivals(iso, uuid, "after the roll")) == 1  # exactly once
    # and the locator, the mapping still naming the spawn uuid, answers the new file
    m = iso.read_mapping(name)
    assert m["uuid"] == uuid
    assert T.locate(iso.cfg, m) == iso.transcript_path(iso.agent_root, new)


def test_trl_a_stale_copy_in_the_default_tree_does_not_hide_the_live_account_transcript(iso):
    """infra-master (account b): a migration left an OLD copy of its session under ~/.claude while
    the live file grew in ~/.claude-b; `find_transcript` returned the dead copy, `payload_ran`
    never saw the sends and every send said rc 5 (delivered-unconfirmed) for a day."""
    import os
    import time

    from cct import transcripts

    cfg = iso.cfg
    uuid = "2d49ab31-6d90-4f25-9b9e-f697b1587fff"
    stale = os.path.join(cfg.projects_dir, "-home-x-org-ops", uuid + ".jsonl")
    live = os.path.join(cfg.claude_dir + "-b", "projects", "-home-x-org-ops", uuid + ".jsonl")
    for path, age in ((stale, 3600), (live, 0)):
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w") as fh:
            fh.write("{}\n")
        os.utime(path, (time.time() - age, time.time() - age))
    assert transcripts.find_transcript(cfg, uuid) == os.path.realpath(live)
    # and the verifier's own question gets the right answer: the delivered text IS in the live file
    import json

    with open(live, "a") as fh:
        fh.write(
            json.dumps(
                {
                    "type": "user",
                    "timestamp": "2026-12-08T23:13:36.000Z",
                    "message": {"role": "user", "content": "[from user@windows] yo"},
                }
            )
            + "\n"
        )
    got = transcripts.find_transcript(cfg, uuid)
    assert transcripts.payload_ran(got, "[from user@windows] yo", 1796771600.0)
    assert not transcripts.payload_ran(stale, "[from user@windows] yo", 1796771600.0)
    # the other way round (the default tree is the live one): unchanged
    os.utime(stale, None)
    os.utime(live, (time.time() - 7200, time.time() - 7200))
    assert transcripts.find_transcript(cfg, uuid) == stale


def test_trl_a_vanished_copy_ranks_oldest_not_a_crash(iso):
    """A candidate that disappears between the lookup and the stat counts as mtime 0."""
    from cct import transcripts

    assert transcripts._mtime(os.path.join(iso.cfg.projects_dir, "nope", "gone.jsonl")) == 0.0
