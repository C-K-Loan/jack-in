"""BRANCH-AS section — name the clone at birth, and let it boot idle (§41).

Two flags on `cct branch`, and the first one retires a race rather than saving
a keystroke. Cloning used to be fork-then-rename: the fork was born
`<parent>-branch-<topic>` and renamed afterwards, which is exactly the sequence
RNI exists to survive (the in-TUI half of a rename can be swallowed, MON-08
then reads a stale title, and a name ends up pointing at nothing). `--as` names
tmux, the mapping and the in-TUI title the FINAL name from t0, so the three can
never disagree and the race class cannot start.

`--no-brief` forks a clone that boots to an idle prompt holding the parent's
context and waits — USER's "clone empty and then I handle it".
"""

import json
import os
import time

import pytest
from conftest import wait_for
from test_br import fork_launch

pytestmark = pytest.mark.integration


def spawn(iso, suffix, *args):
    name = iso.name(suffix)
    iso.run(name, "--detach", "--new", *args, check=0)
    iso.wait_ready(name)
    wait_for(lambda: "Renamed to:" in iso.pane_text(name), desc="titler")
    return name, iso.read_mapping(name)["uuid"]


def newest_title(iso, uuid, cwd=None):
    """The transcript's newest customTitle — the surface MON-08 reads (RNI)."""
    title = None
    for line in open(iso.transcript_path(cwd or iso.agent_root, uuid), errors="ignore"):
        if '"custom-title"' in line:
            title = json.loads(line).get("customTitle")
    return title


def fork_user_turns(iso, uuid, cwd=None):
    """USER records in the fork's own transcript — what --no-brief must leave at zero.

    Counted in the TRANSCRIPT, not in the injection log: the titler's `/rename`
    is a TUI command that produces a custom-title record, not a turn, and
    asserting on raw injections would count it as a delivered message. "Zero
    messages beyond the fork point" means zero USER records.
    """
    path = iso.transcript_path(cwd or iso.agent_root, uuid)
    if not os.path.exists(path):
        return []
    out = []
    for line in open(path, errors="ignore"):
        d = json.loads(line)
        if d.get("type") == "user":
            out.append(d)
    return out


# ── BA-01 — --as names all three surfaces from birth ───────────────────────
def test_ba_01_as_names_mapping_and_tmux_from_birth(iso):
    parent, _ = spawn(iso, "ba1")
    final = iso.name("ba1-final")
    iso.run_in(parent, "branch", "topic", "q?", "--as", final, check=0)
    assert final in iso.live_sessions()  # tmux, at t0
    m = iso.read_mapping(final)
    assert m["tmux_name"] == final and m["is_branch"] is True and m["parent"] == parent
    assert not os.path.exists(iso.mapping_path(f"{parent}-branch-topic"))  # never minted
    assert "former_name" not in m  # no rename happened, so no rename intent exists


def test_ba_01b_as_pins_the_in_tui_title_to_the_final_name(iso):
    """Pinned the way RNI pins it: the TRANSCRIPT's customTitle, not the pane.

    This is the surface MON-08 reads. If it said <parent>-branch-<topic> the
    drift healer would rename the mapping to that, which is the whole class
    --as exists to make impossible.
    """
    parent, _ = spawn(iso, "ba1b")
    final = iso.name("ba1b-final")
    iso.run_in(parent, "branch", "topic", "q?", "--as", final, check=0)
    fl = wait_for(lambda: fork_launch(iso), desc="fork launch recorded")
    buuid = fl[0]["sid"]
    wait_for(
        lambda: newest_title(iso, buuid) == final,
        timeout=20,
        desc="the fork's customTitle IS the final name",
    )


def test_ba_01c_topic_still_labels_the_fork(iso):
    """--as overrides the NAME only — <topic> stays required and still recorded."""
    parent, _ = spawn(iso, "ba1c")
    final = iso.name("ba1c-final")
    iso.run_in(parent, "branch", "ctx-label", "q?", "--as", final, check=0)
    assert iso.read_mapping(final)["topic"] == "ctx-label"
    r = iso.run_in(parent, "branch", "--as", iso.name("ba1c-x"))  # no topic at all
    assert r.returncode == 1 and "usage" in r.stderr


# ── BA-02 — --as goes through the guards, BEFORE forking ───────────────────
def test_ba_02_a_near_miss_name_refuses_before_any_fork(iso):
    parent, _ = spawn(iso, "ba2")
    neighbour = iso.name("ba2-neighbour")
    iso.write_mapping(neighbour, uuid="")
    before = len(fork_launch(iso))
    r = iso.run_in(parent, "branch", "t", "q", "--as", iso.name("ba2-neighbor"))
    assert r.returncode == 2 and "Did you mean" in r.stderr
    assert len(fork_launch(iso)) == before  # nothing was forked — refused FIRST


def test_ba_02b_a_former_name_refuses(iso):
    """RNI-03 reaches --as: a name a rename moved a conversation AWAY from is
    not a free name, whichever entrance you use to mint it."""
    parent, _ = spawn(iso, "ba2b")
    holder, gone = iso.name("ba2b-holder"), iso.name("ba2b-gone")
    iso.write_mapping(holder, uuid="", former_name=gone)
    r = iso.run_in(parent, "branch", "t", "q", "--as", gone)
    assert r.returncode == 2 and holder in r.stderr and "BLANK" in r.stderr


def test_ba_02c_new_overrides_both_guards(iso):
    parent, _ = spawn(iso, "ba2c")
    holder, gone = iso.name("ba2c-holder"), iso.name("ba2c-gone")
    iso.write_mapping(holder, uuid="", former_name=gone)
    iso.run_in(parent, "branch", "t", "q", "--as", gone, "--new", check=0)
    assert gone in iso.live_sessions()


def test_ba_02d_the_64_char_cap_lands_on_the_final_name(iso):
    """The cap must measure what tmux and the mapping filename actually get."""
    parent, _ = spawn(iso, "ba2d")
    r = iso.run_in(parent, "branch", "t", "q", "--as", "a" * 65)
    assert r.returncode == 1 and "too long" in r.stderr and "65" in r.stderr


def test_ba_02e_a_reserved_name_refuses(iso):
    """--as mints an operator-chosen name, so it earns RES-27 like every other
    minting path — the derived name never could be 'kill' or 'human'."""
    parent, _ = spawn(iso, "ba2e")
    r = iso.run_in(parent, "branch", "t", "q", "--as", "kill")
    assert r.returncode == 1 and "reserved name" in r.stderr


# ── BA-03 — --no-brief forks an idle clone ────────────────────────────────
def test_ba_03_no_brief_delivers_nothing_into_the_fork(iso):
    parent, _ = spawn(iso, "ba3")
    iso.run_in(parent, "branch", "idle", "--no-brief", check=0)
    fl = wait_for(lambda: fork_launch(iso), desc="fork launch recorded")
    buuid = fl[0]["sid"]
    iso.wait_ready(f"{parent}-branch-idle")
    time.sleep(2)  # settle: a late brief would land in this window
    assert fork_user_turns(iso, buuid) == []  # ZERO injected messages
    assert not os.path.isdir(os.path.join(iso.cct_dir, "briefs")) or not [
        f for f in os.listdir(os.path.join(iso.cct_dir, "briefs")) if f.endswith(".txt")
    ]


def test_ba_03b_no_brief_needs_no_question(iso):
    parent, _ = spawn(iso, "ba3b")
    iso.run_in(parent, "branch", "idle", "--no-brief", check=0)
    assert f"{parent}-branch-idle" in iso.live_sessions()
    r = iso.run_in(parent, "branch", "solo")  # no question, no --no-brief
    assert r.returncode == 1 and "--no-brief" in r.stderr


def branch_then_titler(iso, monkeypatch, *argv):
    """`cct branch` with its titler HELD, then run to completion in the foreground.

    The titler is detached in production, so from outside there is no moment at which
    "nothing was delivered" is final. Holding the spawn gives one on each side: what
    branch() left in briefs/ when it handed over, and what the titler delivered by the
    time it returned. Returns those pending briefs.
    """
    from cct import cli, lifecycle

    briefs = os.path.join(iso.cct_dir, "briefs")
    held, pending = [], []

    def hold(cmd, env):
        # the brief files only: `<brief>.txt.launch` beside one is the launch stamp, not a brief
        for f in os.listdir(briefs) if os.path.isdir(briefs) else []:
            if not f.endswith(".txt"):
                continue
            with open(os.path.join(briefs, f), encoding="utf-8") as fh:
                pending.append(fh.read())
        held.append(cmd)

    monkeypatch.setenv("HOME", iso.env["HOME"])
    monkeypatch.setattr(lifecycle, "_spawn_detached", hold)
    assert cli.cmd_branch(iso.cfg, list(argv)) == 0
    (cmd,) = held
    iso.run(*cmd[cmd.index("_rename-when-ready") :], check=0)
    return pending


def test_ba_03d_no_brief_suppresses_a_question_that_was_given(iso, monkeypatch):
    """The arm that actually pins the flag, found by mutation.

    test_ba_03 passes a topic and no question, so `question` is "" — and an
    empty brief is dropped downstream anyway (`if brief.strip()`). With a REAL
    question present, the flag is the only thing that can keep the fork idle.

    It must not be judged on a timer: a sleep can end before the detached titler
    delivers, and briefs/ is empty again once the titler has consumed the file.
    """
    parent, _ = spawn(iso, "ba3d")
    question = "this must NOT be delivered"
    pending = branch_then_titler(
        iso, monkeypatch, "quiet", question, "--no-brief", "--from", parent
    )
    assert pending == []  # never even WRITTEN
    buuid = iso.read_mapping(f"{parent}-branch-quiet")["uuid"]
    assert fork_user_turns(iso, buuid) == []

    # the same two observations without the flag, so the zeros above mean something
    pending = branch_then_titler(iso, monkeypatch, "asked", question, "--from", parent)
    assert pending == [question]
    buuid = iso.read_mapping(f"{parent}-branch-asked")["uuid"]
    assert len(fork_user_turns(iso, buuid)) == 1


def test_ba_03c_without_no_brief_the_question_still_lands(iso):
    """The positive control, on the MEASUREMENT as well as the feature.

    A "zero messages" assertion is only worth something if the same counter can
    report one — otherwise a helper that always returns [] would satisfy every
    --no-brief case in this file. So the counter is exercised here in the
    delivering direction, and against a uuid with no transcript at all.
    """
    parent, _ = spawn(iso, "ba3c")
    iso.run_in(parent, "branch", "asked", "does this land?", check=0)
    fl = wait_for(lambda: fork_launch(iso), desc="fork launch recorded")
    buuid = fl[0]["sid"]
    wait_for(
        lambda: any("does this land?" in x["text"] for x in iso.dummy_received(buuid)),
        timeout=15,
        desc="the question delivered when NOT --no-brief",
    )
    turns = wait_for(lambda: fork_user_turns(iso, buuid), timeout=15, desc="a USER record")
    assert len(turns) == 1  # the counter CAN see a turn — the zeros above mean something
    assert fork_user_turns(iso, "00000000-0000-4000-8000-0000000000ff") == []  # no transcript


def test_ba_03e_an_internal_caller_with_no_question_and_no_flag_is_refused(iso):
    """The library guard behind the CLI's own usage check (only reachable directly).

    cmd_branch refuses an empty question before calling in, so this arm exists
    for an INTERNAL caller — and it must name the flag rather than fork a
    session that has been handed nothing to do, which on a pane is
    indistinguishable from a brief that was swallowed.
    """
    from cct import branch as branch_mod
    from cct.errors import CctError
    from cct.resolve import World

    with pytest.raises(CctError) as e:
        branch_mod.branch(iso.cfg, World(iso.cfg), "topic", "", parent=iso.name("nope"))
    assert "--no-brief" in str(e.value) and e.value.exit_code == 1


# ── BA-04 — the two compose: the 1-liner clone ────────────────────────────
def test_ba_04_the_one_liner_clone(iso):
    """`cct branch <topic> --as <final> --no-brief --from <parent>` — USER's ask."""
    parent, _ = spawn(iso, "ba4")
    final = iso.name("ba4-clone")
    iso.run("branch", "demo", "--as", final, "--no-brief", "--from", parent, check=0)
    assert final in iso.live_sessions()
    fl = wait_for(lambda: fork_launch(iso), desc="fork launch recorded")
    buuid = fl[0]["sid"]
    m = iso.read_mapping(final)
    assert m["uuid"] == buuid and m["topic"] == "demo" and m["parent"] == parent
    wait_for(lambda: newest_title(iso, buuid) == final, timeout=20, desc="titled from birth")
    time.sleep(1)
    assert fork_user_turns(iso, buuid) == []  # idle, holding context, waiting


def test_ba_02f_the_derived_name_does_not_earn_the_guards(iso):
    """The `--as`-only guard scope is a RULING, and this is its boundary defended.

    A derived `<parent>-branch-<topic>` name is not operator input: it is a deterministic
    function of a LIVE parent and an already-validated topic, so it keeps plain validation
    plus the collision check and does NOT earn the near-miss / former-name guards. An
    operator-chosen `--as` name is what can be a typo.

    Measured before this case existed: WIDENING `guard_new_name` onto the derived path
    SURVIVED the entire behavioural suite (1220 tests, 0 failures) — the ruling was pinned
    by nothing, so a later edit could have quietly extended the guards and nothing would
    have said so. Only a widening can pin a scope; a removal just reports that the guard
    exists somewhere.
    """
    parent, _ = spawn(iso, "ba2f")
    derived = f"{parent}-branch-t"
    iso.write_mapping(iso.name("ba2f-holder"), uuid="", former_name=derived)
    r = iso.run_in(parent, "branch", "t", "q")
    assert r.returncode == 0, r.stderr  # the DERIVED name is minted despite the former-name

    # Positive control on an INDEPENDENT name, so the pass above measures the guard's SCOPE
    # rather than the guard being absent everywhere. A second former-name, because reusing
    # `derived` would now trip the collision check and refuse for the wrong reason.
    ctl, holder = iso.name("ba2f-ctl"), iso.name("ba2f-ctl-holder")
    iso.write_mapping(holder, uuid="", former_name=ctl)
    r2 = iso.run_in(parent, "branch", "t2", "q", "--as", ctl)
    assert r2.returncode == 2 and holder in r2.stderr
