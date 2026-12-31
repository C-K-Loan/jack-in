"""ACC section — accounts (TEST_SPEC §15)."""

import io
import json
import os
import shutil

import pytest
from conftest import DUMMY, wait_for

pytestmark = pytest.mark.integration


def spawn(iso, suffix, **env):
    name = iso.name(suffix)
    iso.run(name, "--detach", "--new", env=env or None, check=0)
    iso.wait_ready(name)
    wait_for(lambda: "Renamed to:" in iso.pane_text(name), desc="titler")
    return name


def test_acc_01_add_scaffolds_symlink_and_repairs(iso):
    r = iso.run("account", "add", "b", check=0)
    d = iso.claude_dir + "-b"
    link = os.path.join(d, "projects")
    assert os.path.islink(link)
    assert os.path.realpath(link) == os.path.realpath(iso.projects_dir)  # SHARED
    # add over existing: keeps creds, repairs a broken symlink
    with open(os.path.join(d, ".credentials.json"), "w") as fh:
        fh.write("{}")
    os.unlink(link)
    os.symlink("/tmp/wrong-target", link)  # break it
    iso.run("account", "add", "b", check=0)
    assert os.path.realpath(link) == os.path.realpath(iso.projects_dir)  # repaired
    assert os.path.isfile(os.path.join(d, ".credentials.json"))  # creds kept


def test_acc_02_ls_shows_default_extras_creds_shared(iso):
    iso.setup_account("b")  # creds + shared symlink
    iso.run("account", "add", "c", check=0)  # no creds
    out = iso.run("account", "ls", check=0).stdout
    assert "a (default)" in out
    assert "b" in out and "creds:ok" in out
    assert "c" in out and "MISSING-login" in out
    assert "projects:shared" in out


def test_acc_03_set_fleet_and_precedence(iso):
    iso.setup_account("b")
    iso.run("account", "set-fleet", "grove", "b", check=0)
    fmap = json.load(open(iso.cfg.acct_map))
    assert fmap["grove"] == "b"
    # 'a' clears
    iso.run("account", "set-fleet", "grove", "a", check=0)
    assert "grove" not in json.load(open(iso.cfg.acct_map))

    # spawn precedence ladder: --account > mapping(resume) > fleet-map > default
    iso.setup_account("c")
    iso.run("account", "set-fleet", iso.name("flt"), "b", check=0)
    iso.repo("flt")
    # fleet-map applies when no --account and fresh
    n1 = iso.name("flt-dev")
    iso.run(n1, "--detach", "--new", "--fleet", iso.name("flt"), check=0)
    iso.wait_ready(n1)
    assert iso.read_mapping(n1)["account"] == "b"  # from fleet map
    # --account overrides the fleet map
    n2 = iso.name("flt-ops")
    iso.run(n2, "--detach", "--new", "--fleet", iso.name("flt"), "--account", "c", check=0)
    iso.wait_ready(n2)
    assert iso.read_mapping(n2)["account"] == "c"  # --account wins


def test_acc_04_default_account_byte_identical(iso):
    # default account prepends NO env -> the launch argv/env is identical to
    # the no-account path (CCT_SPEC F guarantee)
    plain = spawn(iso, "plain")
    dflt = iso.name("dflt")
    iso.run(dflt, "--detach", "--new", "--account", "a", check=0)
    iso.wait_ready(dflt)
    u1 = iso.read_mapping(plain)["uuid"]
    u2 = iso.read_mapping(dflt)["uuid"]
    l1 = iso.dummy_launch(u1)
    l2 = iso.dummy_launch(u2)
    assert "CLAUDE_CONFIG_DIR" not in l1["env"]  # no account env
    assert "CLAUDE_CONFIG_DIR" not in l2["env"]  # 'a' == no account
    assert iso.read_mapping(plain)["account"] == ""
    assert iso.read_mapping(dflt)["account"] == ""


def test_acc_05_key_based_engine_account_refused_with_hint(iso):
    # SUPERSEDED by 2026-07-11 generalization: refusal class = KEY-BASED engines
    # only (opencode → refuse with a fleet-key hint). Subscription engines accept.
    iso.setup_account("b")
    iso.repo("p")
    kd = iso.cfg.key_dir
    os.makedirs(kd, exist_ok=True)
    with open(os.path.join(kd, iso.name("p") + ".key"), "w") as fh:
        fh.write("sk-or-v1-x")
    r = iso.run(
        iso.name("oc"),
        "--detach",
        "--new",
        "--engine",
        "opencode",
        "--project",
        iso.name("p"),
        "--account",
        "b",
        env={"CCT_ENGINE_CMD_OPENCODE": DUMMY},
    )
    assert r.returncode != 0
    assert "key-based engine" in r.stderr and "fleet" in r.stderr.lower()


def test_acc_06_missing_creds_refused(iso):
    r = iso.run(iso.name("needcreds"), "--detach", "--new", "--account", "zz")
    assert r.returncode != 0
    assert "not set up" in r.stderr and "account add" in r.stderr


# ── ACC-07..10 — the generalization (v1.1) ──────────────────────────────────
def test_acc_07_engine_dispatch(iso):
    from cct.accounts import _account_engine
    from cct.errors import CctError

    # accepted for subscription engines
    assert _account_engine(iso.cfg, "claude").config_home_env == "CLAUDE_CONFIG_DIR"
    assert _account_engine(iso.cfg, "codex").config_home_env == "CODEX_HOME"
    # refused (with fleet-key hint) for key-based engines
    with pytest.raises(CctError) as e:
        _account_engine(iso.cfg, "opencode")
    assert "key-based" in str(e.value) and "key" in str(e.value).lower()


def test_acc_08_codex_account_add_and_spawn(iso):
    # account add --engine codex scaffolds ~/.codex-<x> + sessions symlink
    iso.run("account", "add", "b", "--engine", "codex", check=0)
    d = iso.codex_dir + "-b"
    assert os.path.isdir(d)
    link = os.path.join(d, "sessions")
    assert os.path.islink(link)
    assert os.path.realpath(link) == os.path.realpath(
        os.path.join(iso.codex_dir, "sessions")
    )  # shared store
    # spawn under -a b sets CODEX_HOME; mapping records the account
    iso.setup_codex_account("b")  # add creds
    iso.repo("cx")
    kd = iso.cfg.key_dir
    name = iso.name("cx-dev")
    iso.run(
        name,
        "--detach",
        "--new",
        "--engine",
        "codex",
        "--project",
        iso.name("cx"),
        "--account",
        "b",
        env={"CCT_ENGINE_CMD_CODEX": DUMMY},
        check=0,
    )
    iso.wait_ready(name)
    m = iso.read_mapping(name)
    assert m["account"] == "b" and m["engine"] == "codex"
    launch = iso.dummy_launch(m["uuid"]) if m["uuid"] else iso.dummy_launches()[-1]
    assert launch["env"].get("CODEX_HOME") == iso.codex_dir + "-b"


def test_acc_09_codex_switch_replays_account(iso):
    iso.setup_codex_account("b")
    iso.repo("cx")
    name = iso.name("cx-sw")
    # seed a dormant codex session
    uuid, _ = iso.seed_transcript(iso.agent_root)
    iso.write_mapping(name, uuid=uuid, cwd=iso.agent_root, engine="codex")
    r = iso.run("switch", name, "b", env={"CCT_ENGINE_CMD_CODEX": DUMMY}, check=0)
    launch = wait_for(
        lambda: iso.dummy_launches()[-1] if iso.dummy_launches() else None, desc="codex relaunch"
    )
    # ACC-09: resumed under the new CODEX_HOME (fresh-fallback semantics per
    # RSM-15 since codex has no --session-id wiring yet — the account/home is
    # what's asserted here)
    assert launch["env"].get("CODEX_HOME") == iso.codex_dir + "-b"
    assert iso.read_mapping(name)["account"] == "b"


def test_acc_14_switch_to_default_clears_stale_account(iso):
    # ACC-14 (defect): the forward leg a->b was covered, but the REVERSE
    # b->a (switch back to the DEFAULT account) was never asserted — which is
    # exactly how the stale-@acct-pill bug hid. create_session resolves
    # account="" for the default, but the F6 merge treated "" as "keep",
    # preserving the prior non-default label. Assert the FULL round-trip.
    iso.setup_account("b")
    iso.repo("p")
    name = iso.name("acct-rt")
    # forward: spawn on the non-default account b
    iso.run(name, "--detach", "--new", "--account", "b", "--project", iso.name("p"), check=0)
    iso.wait_ready(name)
    assert iso.read_mapping(name)["account"] == "b"
    # reverse: switch back to the DEFAULT account a — the mapping MUST clear.
    iso.run("switch", name, "a", check=0)
    iso.wait_ready(name)
    assert iso.read_mapping(name)["account"] == ""  # was stale "b" before ACC-14


def test_acc_11_account_name_allowlist_before_mkdir(iso):
    # same validator class as RES-23; 'a'/'default' reserved; hostile names
    # refused BEFORE any mkdir (no scaffold litter on a bad name)
    parent = os.path.dirname(iso.claude_dir)
    for reserved in ("a", "default"):
        r = iso.run("account", "add", reserved)
        assert r.returncode != 0 and "built-in" in r.stderr
    for bad in ("a/b", "a--b", "$(x)", "up--", "a:b", "-lead", "x" * 65):
        before = set(os.listdir(parent)) if os.path.isdir(parent) else set()
        r = iso.run("account", "add", bad)
        assert r.returncode != 0, bad
        after = set(os.listdir(parent)) if os.path.isdir(parent) else set()
        # nothing scaffolded for the hostile name (refused before mkdir)
        assert after == before, bad
    # a valid name scaffolds
    assert iso.run("account", "add", "work2", check=0)
    assert os.path.isdir(iso.claude_dir + "-work2")


def test_acc_10_claude_byte_identity_after_refactor(iso):
    # ACC-04 re-asserted UNCHANGED post-generalization: default claude account
    # prepends NO env — byte-identical to no-account (the sentinel).
    plain = iso.name("plain")
    iso.run(plain, "--detach", "--new", check=0)
    iso.wait_ready(plain)
    dflt = iso.name("dflt")
    iso.run(dflt, "--detach", "--new", "--account", "a", check=0)
    iso.wait_ready(dflt)
    l1 = iso.dummy_launch(iso.read_mapping(plain)["uuid"])
    l2 = iso.dummy_launch(iso.read_mapping(dflt)["uuid"])
    assert "CLAUDE_CONFIG_DIR" not in l1["env"]
    assert "CLAUDE_CONFIG_DIR" not in l2["env"]  # 'a' == no account
    assert "CODEX_HOME" not in l1["env"]  # no cross-engine leak
    assert iso.read_mapping(plain)["account"] == ""
    assert iso.read_mapping(dflt)["account"] == ""


def test_acc_12_cli_switch_fleet_empty_and_usage(iso):
    # ACC-12 cli dispatch: `switch --fleet <f> <acct>` with no live members still updates the
    # default + prints a 0-moved summary; a missing account is a usage error.
    import json

    iso.setup_account("b")
    r = iso.run("switch", "--fleet", iso.name("emptyf"), "b", check=0)
    assert "0 moved" in r.stderr
    assert json.load(open(iso.cfg.acct_map)).get(iso.name("emptyf")) == "b"
    r2 = iso.run("switch", "--fleet", iso.name("f2"), check=None)  # no account
    assert r2.returncode != 0 and "--fleet" in r2.stderr


def test_acc_13_set_fleet_prints_switch_hint(iso):
    # ACC-13: set-fleet points the operator at the mover for LIVE members (discoverability gap).
    iso.setup_account("b")
    r = iso.run("account", "set-fleet", iso.name("grove"), "b", check=0)
    assert "cct switch --fleet" in r.stderr and "b" in r.stderr


# ── SWI (switch-in-place, post-flip UX live-patch) ──────────────────────────
def _sid(iso, name):
    return iso.tmux("display-message", "-p", "-t", f"={name}:", "#{session_id}").stdout.strip()


def test_swi_01_switch_inplace_live_no_kickout(iso):
    # A LIVE session is refreshed via respawn-pane, NOT kill+recreate -> the tmux
    # session SURVIVES (same session_id -> attached client not kicked). account +
    # @acct update; uuid/fleet + @fleet/mouse SURVIVE (C4); resume is lossless
    # (same uuid) under the new account env.
    iso.setup_account("b")
    name = iso.name("swlive")
    iso.run(name, "--detach", "--new", "--fleet", iso.name("flt"), check=0)
    iso.wait_ready(name)
    m0 = iso.read_mapping(name)
    sid0 = _sid(iso, name)
    iso.tmux("set-option", "-t", name, "@fleet", "grove")
    iso.tmux("set-option", "-t", name, "mouse", "on")
    iso.run("switch", name, "b", check=0)
    wait_for(lambda: iso.read_mapping(name).get("account") == "b", desc="account -> b in place")
    assert _sid(iso, name) == sid0 and sid0  # SAME tmux session -> no kick-out
    m1 = iso.read_mapping(name)
    assert m1["uuid"] == m0["uuid"] and m1["fleet"] == m0["fleet"]  # lossless + fields survive
    assert iso.tmux("show-options", "-t", name, "@acct").stdout.split()[-1:] == ["b"]
    assert "grove" in iso.tmux("show-options", "-t", name, "@fleet").stdout  # C4 survives
    assert "on" in iso.tmux("show-options", "-t", name, "mouse").stdout  # C4 survives
    launch = iso.dummy_launches()[-1]
    assert launch["env"].get("CLAUDE_CONFIG_DIR", "").endswith("-b")  # engine under new account
    assert launch["resumed"] and launch["sid"] == m0["uuid"]  # lossless resume, same uuid


def test_swi_02_switch_inplace_to_default_clears(iso):
    # switch BACK to default 'a' in place: account CLEARS (ACC-14 clobber), @acct
    # pill clears, session stays in place, engine runs with NO account env.
    iso.setup_account("b")
    name = iso.name("swdflt")
    iso.run(name, "--detach", "--new", "--account", "b", check=0)
    iso.wait_ready(name)
    sid0 = _sid(iso, name)
    assert iso.read_mapping(name)["account"] == "b"
    iso.run("switch", name, "a", check=0)
    wait_for(lambda: iso.read_mapping(name).get("account") == "", desc="account cleared")
    assert _sid(iso, name) == sid0  # in place
    assert "b" not in iso.tmux("show-options", "-t", name, "@acct").stdout  # pill cleared
    assert "CLAUDE_CONFIG_DIR" not in iso.dummy_launches()[-1]["env"]  # default -> no account env


def test_swi_03_switch_inplace_self_no_relauncher(iso):
    # SELF-switch works with NO detached relauncher: mapping + @acct commit BEFORE
    # the atomic respawn. Driven via run_in so self_session_name resolves to name.
    iso.setup_account("b")
    name = iso.name("swself")
    iso.run(name, "--detach", "--new", check=0)
    iso.wait_ready(name)
    sid0 = _sid(iso, name)
    iso.run_in(name, "switch", name, "b", check=0)
    # self-path commits the mapping BEFORE the respawn, so wait on the RESPAWN
    # launch (dummy re-exec under -b), not the account field, to avoid the race.
    launch = wait_for(
        lambda: next(
            (
                x
                for x in reversed(iso.dummy_launches())
                if x["env"].get("CLAUDE_CONFIG_DIR", "").endswith("-b")
            ),
            None,
        ),
        desc="self switch respawn under -b",
    )
    assert iso.read_mapping(name)["account"] == "b"
    assert _sid(iso, name) == sid0  # in place (no kill, no detached relauncher)
    assert iso.tmux("show-options", "-t", name, "@acct").stdout.split()[-1:] == ["b"]
    assert launch["resumed"]  # lossless resume under the new account


def test_acc_20_a_switch_to_the_default_survives_a_restart_in_a_fleet_mapped_elsewhere(iso):
    """Mac 11-21: `cct switch x a` then `cct restart x` came back on the fleet's account b."""
    iso.setup_account("b")
    iso.repo("p")
    fleet, name = iso.name("fl"), iso.name("acct-pin")
    iso.run("account", "set-fleet", fleet, "b", check=0)
    iso.run(name, "--detach", "--new", "--fleet", fleet, "--project", iso.name("p"), check=0)
    iso.wait_ready(name)
    assert iso.read_mapping(name)["account"] == "b"  # the fleet default applied at spawn
    iso.run("switch", name, "a", check=0)
    iso.wait_ready(name)
    assert iso.read_mapping(name)["account"] == "default"  # recorded, not "" (which falls through)
    iso.run("restart", name, check=0)
    iso.wait_ready(name)
    assert iso.read_mapping(name)["account"] == "default"  # the restart kept the session's choice
    iso.run("switch", name, "b", check=0)  # and a real account still records itself
    iso.wait_ready(name)
    assert iso.read_mapping(name)["account"] == "b"


def test_acc_21_recorded_account_only_pins_inside_a_fleet_mapped_elsewhere(iso):
    from cct import lifecycle

    iso.setup_account("b")
    fleet = iso.name("fl2")
    rec = lambda f, a, lab: lifecycle._recorded_account(iso.cfg, f, a, lab)  # noqa: E731
    assert rec(fleet, "a", "") == ""  # no fleet account: unchanged (ACC-14)
    assert rec("", "a", "") == ""
    iso.run("account", "set-fleet", fleet, "b", check=0)
    import dataclasses

    cfg = dataclasses.replace(iso.cfg)  # fresh read of the fleet map
    assert lifecycle._recorded_account(cfg, fleet, "a", "") == "default"
    assert lifecycle._recorded_account(cfg, fleet, "b", "b") == "b"
    assert lifecycle._recorded_account(cfg, fleet, "x", "") == ""  # not a default-family name


# ── sweep 12-25: one spelling, a map that is checked, and no lost conversation ───────────────
def test_acc_22_set_fleet_refuses_an_account_that_is_not_set_up(iso):
    from cct import accounts, lifecycle
    from cct.errors import CctError
    from cct.resolve import World

    with pytest.raises(CctError, match="'typo' is not set up on this host"):
        accounts.set_fleet(iso.cfg, None, "f1", "typo")
    with pytest.raises(CctError, match="not set up"):
        lifecycle.switch_fleet(iso.cfg, World(iso.cfg), "f1", "typo")
    assert lifecycle._fleet_account(iso.cfg, "f1") == ""
    iso.setup_account("b")
    accounts.set_fleet(iso.cfg, None, "f1", "B")
    assert lifecycle._fleet_account(iso.cfg, "f1") == "b"  # stored in its one spelling
    accounts.set_fleet(iso.cfg, None, "f1", "main")  # a name of the default account clears
    assert lifecycle._fleet_account(iso.cfg, "f1") == ""


def test_acc_23_the_account_name_has_one_spelling(iso):
    from cct import accounts, engines, lifecycle
    from cct.errors import CctError

    eng = engines.get(iso.cfg, "claude")
    home = iso.setup_account("b")
    for word in ("b", "B"):
        assert lifecycle._account_env(iso.cfg, eng, word) == ({eng.config_home_env: home}, "b")
    assert lifecycle._account_env(iso.cfg, eng, "A") == ({}, "")
    with pytest.raises(CctError, match="built-in"):
        accounts.add(iso.cfg, None, "A")
    assert not os.path.exists(iso.claude_dir + "-a")


def test_acc_24_a_resume_stays_on_the_account_it_ran_on(iso):
    from types import SimpleNamespace

    from cct import accounts, lifecycle

    iso.setup_account("b")
    accounts.set_fleet(iso.cfg, None, "f1", "b")

    def acct(mode, prev, flag=""):
        return lifecycle._resolve_account(
            iso.cfg, SimpleNamespace(mode=mode), SimpleNamespace(account=flag), prev, "f1"
        )

    assert acct("resume", {"account": ""}) == "default"  # it ran on the default account
    assert acct("resume", {"account": "c"}) == "c"
    assert acct("resume", {"account": ""}, "b") == "b"
    assert acct("resume", {}) == "b"  # no record at all: the fleet's
    assert acct("fresh", {"account": ""}) == "b"


def _unshared(iso, x):
    """An account home that was logged in before `cct account add`: a real projects/ dir."""
    home = iso.claude_dir + "-" + x
    os.makedirs(os.path.join(home, "projects"))
    with open(os.path.join(home, ".credentials.json"), "w") as fh:
        fh.write("{}")
    return home


def test_acc_25_a_home_with_its_own_store_is_refused_by_add_and_left_alone(iso):
    from cct import accounts
    from cct.errors import CctError

    home = _unshared(iso, "c")
    with pytest.raises(CctError, match=r"is a real directory .* not shared"):
        accounts.add(iso.cfg, None, "c")
    assert os.listdir(os.path.join(home, "projects")) == []
    assert not os.path.islink(os.path.join(home, "projects"))


def test_acc_26_a_move_that_would_lose_the_conversation_is_refused(iso):
    home = _unshared(iso, "c")
    uuid, _ = iso.seed_transcript(iso.agent_root)
    name = iso.name("stays")
    iso.write_mapping(name, uuid=uuid, cwd=iso.agent_root)
    for argv in (("switch", name, "c"), (name, "--detach", "--account", "c")):
        r = iso.run(*argv, check=None)
        assert r.returncode != 0 and "lose its conversation" in r.stderr
    assert iso.read_mapping(name).get("account", "") == "" and iso.dummy_launches() == []
    # the whole conversation was carried over by hand: nothing would be lost, so it moves
    src = iso.transcript_path(iso.agent_root, uuid)
    there = os.path.join(home, "projects", os.path.basename(os.path.dirname(src)))
    os.makedirs(there)
    shutil.copy(src, there)
    iso.run("switch", name, "c", "--dry-run", check=0)


def test_acc_27_ls_lists_only_homes_that_look_like_an_account(iso, capsys):
    from cct import accounts

    iso.setup_account("b")
    os.makedirs(iso.claude_dir + "-mem")  # another tool's folder
    accounts.ls(iso.cfg, None)
    out = capsys.readouterr().out
    assert "-b " in out and "-mem" not in out


@pytest.fixture
def split(iso):
    """(move, src, dst): one conversation in the default store, account c with its own store."""
    from cct import accounts, engines

    eng = engines.get(iso.cfg, "claude")
    home = _unshared(iso, "c")
    uuid, _ = iso.seed_transcript(iso.agent_root)
    src = iso.transcript_path(iso.agent_root, uuid)
    with open(src, "a") as fh:
        fh.writelines(f'{{"n": {n}}}\n' for n in range(50))
    dst = os.path.join(home, "projects", os.path.relpath(src, iso.projects_dir))
    os.makedirs(os.path.dirname(dst))

    def move(new="c", old="", *uuids):
        m = {"account": old, "cwd": iso.agent_root}
        accounts.refuse_split(iso.cfg, eng, "x", m, new, *(uuids or (uuid,)))

    return move, src, dst


def _lines(path):
    with open(path) as fh:
        return fh.readlines()


def _write(path, lines):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w") as fh:
        fh.writelines(lines)


def test_acc_28_only_the_same_conversation_in_the_same_folder_counts(split):
    from cct.errors import CctError

    move, src, dst = split
    rows = _lines(src)
    store = os.path.dirname(os.path.dirname(dst))
    base = os.path.basename(dst)

    def refused(why):
        with pytest.raises(CctError, match=why) as e:
            move()
        assert f"copy {src} there" in str(e.value)  # it says how to carry it
        assert "Nothing was changed" in str(e.value)

    refused("does not hold it")
    _write(os.path.join(store, "-other-folder", base), rows)  # a copy under another project
    refused("does not hold it")
    _write(os.path.join(os.path.dirname(dst), base[:-6], "subagents", base), rows)
    refused("does not hold it")  # a subagent's file with the uuid in its name
    _write(dst, [])
    refused("holds an older copy")
    _write(dst, rows[:10])
    refused("holds an older copy")
    _write(dst, ['{"n": "other"}\n', *rows])
    refused("holds a different copy")
    _write(dst, rows)
    move()
    _write(dst, [*rows, '{"n": 50}\n'])  # it already went on there
    move()
    with pytest.raises(CctError, match=r"to account 'a'.*holds an older copy"):
        move("a", "c")  # and back: the store it left has only the old state


def test_acc_29_what_cannot_be_compared_is_refused_and_no_conversation_is_free(split):
    from cct.errors import CctError

    move, _src, dst = split
    os.makedirs(dst)
    with pytest.raises(CctError, match="cannot be compared"):
        move()
    move("c", "", "never-started", "")


def test_acc_30_the_copy_the_engine_opens_is_the_one_compared(iso):
    from cct import accounts
    from cct.transcripts import encode

    store = os.path.join(iso.state_dir, "store")
    old, new = (os.path.join(store, d, "u1.jsonl") for d in (encode("/w/p"), "-w-q"))
    for path, at in ((old, 100), (new, 200)):
        _write(path, ["{}\n"])
        os.utime(path, (at, at))
    assert accounts._conversation(store, "u1", "/w/p") == os.path.relpath(old, store)
    assert accounts._conversation(store, "u1", "/gone") == os.path.relpath(new, store)  # newest
    rollout = os.path.join(store, "2026", "12", "24", "rollout-2026-12-24T10-00-00-u2.jsonl")
    _write(rollout, ["{}\n"])
    assert accounts._conversation(store, "u2", "/w/p") == os.path.relpath(rollout, store)


def test_acc_31_add_repairs_a_link_to_the_wrong_place_as_before(iso, capsys):
    from cct import accounts

    wrong = os.path.join(iso.state_dir, "elsewhere")
    os.makedirs(wrong)
    os.makedirs(iso.claude_dir + "-d")
    os.symlink(wrong, os.path.join(iso.claude_dir + "-d", "projects"))
    accounts.add(iso.cfg, None, "d")
    assert "repaired projects symlink" in capsys.readouterr().err


def test_acc_32_a_real_directory_is_never_replaced_by_the_link(tmp_path):
    from cct import accounts

    own, shared = tmp_path / "projects", tmp_path / "shared"
    own.mkdir()
    shared.mkdir()
    (own / "kept").write_text("x")
    said = io.StringIO()
    accounts._ensure_symlink(str(own), str(shared), said)
    assert not own.is_symlink() and (own / "kept").read_text() == "x" and not said.getvalue()
