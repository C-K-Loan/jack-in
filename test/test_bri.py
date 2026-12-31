"""BRI section — branch inheritance (TEST_SPEC §38).

Cloning was "janky and slow" all week for one reason: `cct branch` forked the
conversation but not the CONTEXT AROUND it. The fork launched on the profile
default account no matter what the parent was on, so forks of account-b parents
landed on account a — two of them hit USER's usage cap and stalled until someone
hand-switched them — and the mapping recorded no fleet, so every clone needed
fleet (and often cwd) hand-edited in afterwards.

A fork IS the parent's conversation: it inherits the parent's account and fleet,
and `--cwd` exists for the one thing that genuinely differs per branch. Note the
account has TWO surfaces and they are not the same thing (_auth_env FIELD
FINDING 1): the mapping FIELD (what `cct ls` shows) and the config-home in the
spawn ENV (what the process actually runs on). One arm each, so a fix to one can
never masquerade as a fix to both.
"""

import os

import pytest
from conftest import wait_for
from test_br import fork_launch

from cct import branch as branch_mod
from cct import mapping as mapping_mod
from cct.transcripts import encode

pytestmark = pytest.mark.integration

FAKE_A = "sk-ant-oat01-FAKE-BRI-AA"
FAKE_B = "sk-ant-oat01-FAKE-BRI-BB"
TOKEN_KEY = "CLAUDE_CODE_OAUTH_TOKEN"  # noqa: S105 env-var NAME, not a secret


def put_token(iso, acct, value):
    d = os.path.join(iso.cct_dir, "tokens")
    os.makedirs(d, exist_ok=True)
    with open(os.path.join(d, acct + ".token"), "w") as fh:
        fh.write(value)


def spawn(iso, suffix, *args):
    name = iso.name(suffix)
    iso.run(name, "--detach", "--new", *args, check=0)
    iso.wait_ready(name)
    wait_for(lambda: "Renamed to:" in iso.pane_text(name), desc="titler")
    return name


def parent_on_b(iso, suffix, *args):
    """A parent genuinely running on account b (the shape that stalled)."""
    acct_dir = iso.setup_account("b")
    put_token(iso, "a", FAKE_A)
    put_token(iso, "b", FAKE_B)
    return spawn(iso, suffix, "--account", "b", *args), acct_dir


# ── BRI-01 — account + fleet inheritance ──────────────────────────────────
def test_bri_01_fork_mapping_carries_the_parents_account(iso):
    # ARM 1 of 2: the recorded FIELD (what the roster and `cct switch` read).
    parent, _ = parent_on_b(iso, "b01")
    iso.run_in(parent, "branch", "acct", "whose account?", check=0)
    assert iso.read_mapping(f"{parent}-branch-acct")["account"] == "b"


def test_bri_01b_fork_process_starts_on_the_parents_account(iso):
    # ARM 2 of 2: the PROCESS. The field alone is a label; the config-home is
    # what decides which subscription the fork actually spends.
    parent, acct_dir = parent_on_b(iso, "b01b")
    iso.run_in(parent, "branch", "acct", "whose usage cap?", check=0)
    fl = wait_for(lambda: fork_launch(iso), desc="fork launch recorded")
    assert fl[0]["env"].get("CLAUDE_CONFIG_DIR") == acct_dir
    assert fl[0]["env"].get(TOKEN_KEY) == FAKE_B  # the token rides with its own home


def test_bri_01d_the_full_history_clone_lands_in_the_accounts_own_tree(iso):
    """THE INVERTED TRAP (cct-architect's correction, 2026-10-11), pinned in the host-b SHAPE.

    A non-default account launches the engine with its OWN config home and the engine DERIVES its
    projects dir from that - measured on host-b, where ~/.claude-b/projects is a REAL directory
    holding a B-auth run's output. On host-a that path is a SYMLINK to the default tree, which is
    why my first local measurement read the behaviour BACKWARDS and nearly hardcoded the default.

    THE HARNESS SYMLINKS IT TOO (`setup_account`, "the way `cct account add` will"), so this case
    has to UNDO that first: with the two trees folded into one inode, a hardcoded default and a
    derived root are indistinguishable and the arm for this decision SURVIVES - measured. Here the
    account tree is a REAL directory holding the parent's transcript, so a root-blind
    implementation finds no parent, declines the clone, and silently degrades to a context-window
    fork.
    """
    import os
    import shutil

    parent, acct_dir = parent_on_b(iso, "b01d")
    puuid = iso.read_mapping(parent)["uuid"]
    # host-b shape: a REAL account projects tree that owns the parent's transcript
    link = os.path.join(acct_dir, "projects")
    shared = iso.cfg.projects_dir
    assert os.path.islink(link)  # the harness/product scaffolding this case must undo
    os.unlink(link)
    shutil.copytree(shared, link)
    src = os.path.join(shared, encode(iso.agent_root), puuid + ".jsonl")
    assert os.path.exists(src), "the parent's transcript must exist before the tree split"
    os.remove(src)  # only the ACCOUNT tree has it now, exactly as on the real box

    iso.run_in(parent, "branch", "tree", "where does the clone land?", check=0)
    m = iso.read_mapping(f"{parent}-branch-tree")
    assert m["account"] == "b"
    assert m.get("forked_from") == puuid, "the clone must be taken from the ACCOUNT's tree"
    clone = os.path.join(link, encode(iso.agent_root), m["uuid"] + ".jsonl")
    assert os.path.exists(clone), f"clone not in the account tree: {clone}"
    assert not os.path.exists(os.path.join(shared, encode(iso.agent_root), m["uuid"] + ".jsonl"))


def test_bri_01c_fork_mapping_carries_the_parents_fleet(iso):
    # Separate arm: fleet is what `cct who`, broadcast and the fleet-key lookup
    # scope on, and it was the other field every clone needed hand-edited.
    iso.repo("flt")
    fleet = iso.name("flt")
    parent = spawn(iso, "b01c", "--fleet", fleet)
    iso.run_in(parent, "branch", "flt", "which fleet?", check=0)
    assert iso.read_mapping(f"{parent}-branch-flt")["fleet"] == fleet


def test_bri_01d_a_default_account_parent_forks_byte_identically(iso):
    # The rollback guarantee (CFG-08): with nothing set, inheritance resolves to
    # the default and prepends NOTHING — no config-home, exactly as before.
    put_token(iso, "a", FAKE_A)
    parent = spawn(iso, "b01d")
    iso.run_in(parent, "branch", "plain", "unchanged?", check=0)
    fl = wait_for(lambda: fork_launch(iso), desc="fork launch recorded")
    assert "CLAUDE_CONFIG_DIR" not in fl[0]["env"]
    assert iso.read_mapping(f"{parent}-branch-plain")["account"] == ""


# ── BRI-02 — --cwd ────────────────────────────────────────────────────────
def test_bri_02_cwd_flag_places_the_fork(iso):
    parent = spawn(iso, "b02")
    where = iso.repo("b02-elsewhere")
    iso.run_in(parent, "branch", "here", "where do I run?", "--cwd", where, check=0)
    bname = f"{parent}-branch-here"
    assert iso.read_mapping(bname)["cwd"] == where
    fl = wait_for(lambda: fork_launch(iso), desc="fork launch recorded")
    assert fl[0]["cwd"] == where  # the PROCESS, not just the record


def test_bri_02b_without_the_flag_the_fork_inherits_the_parents_cwd(iso):
    where = iso.repo("b02b-proj")
    parent = iso.name("b02b")
    iso.run(parent, "--detach", "--new", "--cwd", where, check=0)
    iso.wait_ready(parent)
    wait_for(lambda: "Renamed to:" in iso.pane_text(parent), desc="titler")
    iso.run_in(parent, "branch", "inherit", "where?", check=0)
    assert iso.read_mapping(f"{parent}-branch-inherit")["cwd"] == where


def test_bri_02c_a_bad_cwd_refuses_instead_of_reparenting(iso):
    # A typo'd --cwd must be a usage error, never a silent landing at the root:
    # a fork that quietly runs somewhere else is how "janky" starts.
    parent = spawn(iso, "b02c")
    r = iso.run_in(parent, "branch", "rel", "q", "--cwd", "relative/path")
    assert r.returncode == 1 and "absolute" in r.stderr
    r2 = iso.run_in(parent, "branch", "gone", "q", "--cwd", "/nonexistent-bri-zzz")
    assert r2.returncode == 1 and "does not exist" in r2.stderr
    assert not os.path.isfile(iso.mapping_path(f"{parent}-branch-rel"))


def test_bri_02d_a_vanished_parent_cwd_still_branches(iso):
    # Inherited cwd is best-effort by contract (unlike an explicit --cwd): a
    # parent whose dir was deleted must still fork, landing at the agent root.
    name = iso.name("b02d")
    iso.write_mapping(name, cwd="/nonexistent-parent-cwd-zzz")
    m = mapping_mod.load(iso.cfg, name)
    assert branch_mod._branch_cwd(iso.cfg, m, "") == iso.agent_root


# ── BRI-03 — the documented surprises ─────────────────────────────────────
def test_bri_03_the_name_cap_error_names_what_it_measured(iso):
    # The 64-char cap is right; the SURPRISE was that the count is taken on the
    # normalized, prefixed name, not on what the operator typed.
    parent = spawn(iso, "b03")
    r = iso.run_in(parent, "branch", "T" * 64, "q")
    assert r.returncode == 1
    assert "too long" in r.stderr and "NORMALIZED" in r.stderr
    assert "t" * 64 in r.stderr  # the lowercased name it actually measured


def test_bri_03b_the_usage_line_documents_normalization_and_cwd(iso):
    r = iso.run("branch", "only-a-topic")
    assert r.returncode == 1
    assert "--cwd <dir>" in r.stderr and "NORMALIZED" in r.stderr
