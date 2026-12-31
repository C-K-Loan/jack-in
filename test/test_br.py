"""BR section — branch (advisor fork) (TEST_SPEC §17)."""

import pytest
from conftest import wait_for

pytestmark = pytest.mark.integration


def spawn(iso, suffix):
    name = iso.name(suffix)
    iso.run(name, "--detach", "--new", check=0)
    iso.wait_ready(name)
    wait_for(lambda: "Renamed to:" in iso.pane_text(name), desc="titler")
    return name, iso.read_mapping(name)["uuid"]


def fork_launch(iso):
    """Every BRANCH launch, whichever fork mechanism ran.

    FULL-HISTORY FORK changed the argv: with the parent's file CLONED and re-keyed, the launch is
    a plain `--resume <branch uuid>` and carries no `--fork-session`. Tests whose subject is the
    kickoff, the account, the title or the refusal want "the branch launched" and must not depend
    on which mechanism produced it; the mechanism itself is pinned in test_fhf.py and by
    `legacy_fork_launch` below.
    """
    return [x for x in iso.dummy_launches() if "--resume" in x["argv"]]


def legacy_fork_launch(iso):
    """Only the pre-full-history shape (`--fork-session`): the CCT_FORK_FULL_HISTORY=off path."""
    return [x for x in iso.dummy_launches() if "--fork-session" in x["argv"]]


def test_br_01_fork_resumes_its_own_full_history_clone(iso):
    """FULL-HISTORY FORK: the branch resumes a CLONE of the parent's file, not the parent.

    THIS CASE USED TO ASSERT THE OPPOSITE ARGV — `--fork-session` plus the PARENT's uuid — which
    is the mechanism that gives a clone only the parent's context window (measured 268 lines
    against a 16,258-line parent), so scrolling the fork to the top showed a conversation that
    began at the last compaction summary. The legacy argv is still a supported path and is pinned
    by test_br_01b with the rollback knob set.
    """
    parent, puuid = spawn(iso, "parent")
    iso.run_in(parent, "branch", "cache", "should we add a cache layer?", check=0)
    bname = f"{parent}-branch-cache"
    assert bname in iso.live_sessions()
    m = iso.read_mapping(bname)
    buuid = m["uuid"]
    fl = wait_for(lambda: fork_launch(iso), desc="branch launch recorded")
    argv = fl[0]["argv"]
    # the launch resumes the BRANCH's own id, and asks for no fork at all
    assert argv[argv.index("--resume") + 1] == buuid
    assert "--fork-session" not in argv and "--session-id" not in argv
    assert fl[0]["sid"] != puuid  # branch has its OWN transcript
    # the clone is on disk, re-keyed, and the mapping records what it was copied from
    clone = iso.transcript_path(iso.agent_root, buuid)
    import json as _json

    rows = [_json.loads(l) for l in open(clone) if l.strip()]
    assert rows and {r.get("sessionId") for r in rows} == {buuid}
    # `fork_rows` is the FORK ROW INDEX — a PREFIX of the clone, not its current length: the
    # resume appends its own rows the moment the branch starts, so an equality here would be a
    # race against the engine rather than a fact about the fork.
    assert m["forked_from"] == puuid
    assert 1 <= m["fork_rows"] <= len(rows)
    assert m["is_branch"] is True and m["parent"] == parent and m["topic"] == "cache"


def test_br_01b_the_rollback_knob_restores_the_legacy_fork(iso):
    """`CCT_FORK_FULL_HISTORY=off` -> the pre-2026-10-11 argv, unchanged, and NO clone written.

    Shaped like BRIEF-UUID's switch: it stops cct COPYING and nothing else. The knob exists
    because one acceptance criterion is UNMEASURED (whether resuming a full copy of a COMPACTED
    parent reconstructs the parent's context rather than replaying the file), so a field surprise
    costs an env var instead of a revert.
    """
    parent, puuid = spawn(iso, "parent")
    iso.run_in(parent, "branch", "cache", "q?", env={"CCT_FORK_FULL_HISTORY": "off"}, check=0)
    bname = f"{parent}-branch-cache"
    fl = wait_for(lambda: legacy_fork_launch(iso), desc="legacy fork launch")
    argv = fl[0]["argv"]
    assert "--fork-session" in argv and argv[argv.index("--resume") + 1] == puuid
    m = iso.read_mapping(bname)
    assert argv[argv.index("--session-id") + 1] == m["uuid"]  # D4: still pre-minted
    assert "forked_from" not in m and "fork_rows" not in m  # never minted on the legacy path
    import os as _os

    assert not _os.path.exists(iso.transcript_path(iso.agent_root, m["uuid"] + ".clone"))


def test_br_02_parent_transcript_untouched(iso):
    parent, puuid = spawn(iso, "parent")
    tp = iso.transcript_path(iso.agent_root, puuid)
    before = open(tp, "rb").read()
    iso.run_in(parent, "branch", "idea", "explore this", check=0)
    wait_for(lambda: fork_launch(iso), desc="fork")
    import time

    time.sleep(1.0)  # let the fork settle
    assert open(tp, "rb").read() == before  # parent byte-untouched


def test_br_03_refusals(iso):
    parent, _ = spawn(iso, "parent")
    iso.run_in(parent, "branch", "topic", "q", check=0)
    # collision: same branch name again
    r = iso.run_in(parent, "branch", "topic", "q2")
    assert r.returncode != 0 and "already exists" in r.stderr
    # dormant parent -> refuse
    dead = iso.name("dead")
    iso.write_mapping(dead, uuid="11111111-1111-4111-8111-111111111111")
    r2 = iso.run("branch", "t", "q", "--from", dead)
    assert r2.returncode != 0 and "not a live session" in r2.stderr
    # parent with no uuid -> unresolvable refuse
    nouuid = iso.name("nouuid")
    iso.run(nouuid, "--detach", "--new", check=0)
    iso.wait_ready(nouuid)
    import cct.mapping as m

    m.set_fields(iso.cfg, nouuid, uuid="")
    r3 = iso.run("branch", "t", "q", "--from", nouuid)
    assert r3.returncode != 0 and "uuid" in r3.stderr
    # #50-B D4: an engine WITHOUT per-conversation ids cannot fork — explicit
    codexish = iso.name("codexish")
    iso.run(codexish, "--detach", "--new", check=0)
    iso.wait_ready(codexish)
    m.set_fields(iso.cfg, codexish, engine="codex")
    r4 = iso.run("branch", "t", "q", "--from", codexish)
    assert r4.returncode != 0 and "cannot branch" in r4.stderr


def test_br_04_kickoff_injected_after_ready(iso):
    parent, _ = spawn(iso, "parent")
    iso.run_in(parent, "branch", "review", "what do you think of X?", check=0)
    bname = f"{parent}-branch-review"
    fl = wait_for(lambda: fork_launch(iso), desc="fork")
    buuid = fl[0]["sid"]
    # the question lands in the branch once ready (reuses the brief machinery)
    wait_for(
        lambda: any("what do you think of X?" in x["text"] for x in iso.dummy_received(buuid)),
        timeout=12,
        desc="question delivered to branch",
    )


def test_br_05_yolo_and_reparented_cwd(iso, human_caller):
    # branch.py:71 (yolo flags appended when yolo-forever is on) + branch.py:64
    # (parent's recorded cwd no longer exists -> the branch reparents to agent_root).
    from cct import cli
    from cct import mapping as mapping_mod

    assert cli.cmd_yolo(iso.cfg, ["forever"]) == 0  # yolo_forever(cfg) -> True
    parent, puuid = spawn(iso, "yoloparent")
    mapping_mod.set_fields(iso.cfg, parent, cwd="/nonexistent-branch-cwd-zzz")  # 64 trigger
    iso.run_in(parent, "branch", "spike", "explore this?", check=0)
    bname = f"{parent}-branch-spike"
    fl = wait_for(lambda: fork_launch(iso), desc="fork launch recorded")
    argv = fl[0]["argv"]
    assert "--dangerously-skip-permissions" in argv  # 71: yolo flag on the fork
    assert iso.read_mapping(bname)["cwd"] == iso.agent_root  # 64: reparented to root


def test_br_06_branch_identity_preminted_d4(iso):
    # #50-B D4 (#35 root-cause fix): branch = NEW identity — engine uuid
    # PRE-MINTED via --session-id at the fork spawn, fresh cct_uuid, and a
    # rename-proof parent_cct_uuid next to the legacy parent NAME.
    parent, puuid = spawn(iso, "idparent")
    pcid = iso.read_mapping(parent)["cct_uuid"]
    iso.run_in(parent, "branch", "ident", "q?", check=0)
    bname = f"{parent}-branch-ident"
    fl = wait_for(lambda: fork_launch(iso), desc="fork launch recorded")
    argv = fl[0]["argv"]
    m = iso.read_mapping(bname)
    # empty-uuid branches are impossible-by-construction: mapping knows the
    # conversation id at t0 and it IS what the engine launched under
    assert m["uuid"] and m["uuid"] == fl[0]["sid"]
    assert m["uuid"] != puuid
    # D4 SURVIVES THE MECHANISM CHANGE, in a different spelling: the id is still minted BEFORE the
    # launch and the launch still runs under exactly that id — it is now the uuid the pre-seeded
    # clone is keyed to and resumed by, rather than a --session-id argument. The legacy
    # `--session-id` form is pinned on the knob path by test_br_01b.
    assert argv[argv.index("--resume") + 1] == m["uuid"]
    # fresh cct identity + parent linkage by stable id
    assert m["cct_uuid"] and m["cct_uuid"] != pcid
    assert m["parent"] == parent and m["parent_cct_uuid"] == pcid
    # ruling 2026-07-27: the RECORD carries the id ONLY — display name is
    # derived at render, never stored on the record
    brec = iso.find_id_record(bname)[0]
    assert brec["parent_cct_uuid"] == pcid and "parent" not in brec
    # #35 nicety: the branch pane is titled the BRANCH name (forced despite
    # the fork carrying the parent's title in its context)
    wait_for(lambda: f"Renamed to: {bname}" in iso.pane_text(bname), desc="branch titled")


def test_br_07_question_redelivered_when_dialog_eats_it(iso):
    # #50-B (#35 nicety): the first injection is swallowed (DROP_FIRST_INJECT
    # models a post-ready dialog eating it); the VERIFIED retry re-types it.
    import time as time_mod

    parent, _ = spawn(iso, "eatparent")
    q = "did the dialog eat this?"
    iso.run_in(
        parent,
        "branch",
        "eaten",
        q,
        env={"CCT_TEST_FORWARD_ENV": "DROP_FIRST_INJECT", "DROP_FIRST_INJECT": "1"},
        check=0,
    )
    fl = wait_for(lambda: fork_launch(iso), desc="fork launch recorded")
    tp = fl[0]["transcript"]

    def turns(path=tp):
        try:
            with open(path) as fh:
                return sum(1 for line in fh if '"user"' in line and q in line)
        except OSError:
            return 0

    assert turns(tp + ".absent") == 0  # missing-file arc, deterministically
    wait_for(lambda: turns() >= 1, timeout=30, desc="question redelivered after the eat")
    time_mod.sleep(2)  # settle: prove the retry did not double-deliver
    assert turns() == 1
