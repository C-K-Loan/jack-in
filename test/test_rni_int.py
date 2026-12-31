"""RNI integration — rename integrity end-to-end (TEST_SPEC §37).

Unit-tier arms live in test_rni.py; these drive the real CLI against real tmux
and the dummy engine, including one case that replays the whole 2026-08-19
cloudco-config-deslop chain link by link.
"""

import json
import os
import time

import pytest
from conftest import wait_for

pytestmark = pytest.mark.integration

_FAST_VERIFY = {"CCT_RENAME_VERIFY_TIMEOUT": "1"}


def spawn(iso, suffix):
    name = iso.name(suffix)
    iso.run(name, "--detach", "--new", check=0)
    iso.wait_ready(name)
    wait_for(lambda: "Renamed to:" in iso.pane_text(name), desc="titler")
    return name


def newest_title(iso, uuid):
    """The transcript's newest customTitle — the surface MON-08 reads."""
    title = None
    jf = iso.transcript_path(iso.agent_root, uuid)
    for line in open(jf, errors="ignore"):
        if '"custom-title"' in line:
            d = json.loads(line)
            title = d.get("customTitle")
    return title


def test_rni_int_01_a_rename_whose_title_never_lands_exits_nonzero(iso):
    # The defect verbatim: the in-TUI half is swallowed, so the session keeps
    # calling itself OLD. That must be a LOUD failure, not a reported success.
    old = spawn(iso, "int1-old")
    uuid = iso.read_mapping(old)["uuid"]
    new = iso.name("int1-new")
    iso.drop_renames(9)
    r = iso.run("rename", old, new, env=_FAST_VERIFY)
    assert r.returncode == 3, r.stderr
    assert "did NOT land" in r.stderr and old in r.stderr
    # the OTHER surfaces did move (the failure is honest about where it stands)
    assert new in iso.live_sessions() and os.path.isfile(iso.mapping_path(new))
    assert newest_title(iso, uuid) == old  # ...and the title is provably stale


def test_rni_int_02_one_swallowed_rename_is_retried_and_lands(iso):
    old = spawn(iso, "int2-old")
    uuid = iso.read_mapping(old)["uuid"]
    new = iso.name("int2-new")
    iso.drop_renames(1)  # ONLY the first attempt is eaten
    r = iso.run("rename", old, new, env=_FAST_VERIFY, check=0)
    assert "renamed" in r.stderr
    assert newest_title(iso, uuid) == new  # the retry did the job


def test_rni_int_03_a_clean_rename_still_reports_success(iso):
    # Positive control: the gate must not be vacuous — nothing dropped, rc 0,
    # and the verification is what proves the title is really there.
    old = spawn(iso, "int3-old")
    uuid = iso.read_mapping(old)["uuid"]
    new = iso.name("int3-new")
    iso.run("rename", old, new, env=_FAST_VERIFY, check=0)
    assert newest_title(iso, uuid) == new
    assert iso.read_mapping(new)["former_name"] == old
    # and the abandoned name is now guarded: no blank session under it (RNI-03)
    r = iso.run(old, "--detach")
    assert r.returncode == 2 and new in r.stderr and "BLANK" in r.stderr
    assert not os.path.isfile(iso.mapping_path(old))


def test_rni_int_04_the_config_deslop_chain_cannot_complete(iso):
    """Replay of the 2026-08-19 history-loss incident, link by link.

    (1) rename runs, tmux+mapping move, the in-TUI /rename silently fails;
    (2) MON-08 'heals' tmux+mapping BACK to the old name;
    (3) `cct <newname>` matches nothing and verbatim-creates a blank impostor.
    Every link is asserted, so a regression in ANY arm fails this case.
    """
    old = spawn(iso, "dslop-old")
    uuid = iso.read_mapping(old)["uuid"]
    new = iso.name("dslop-new")

    # LINK 1 — the rename cannot land its title, and says so instead of lying.
    iso.drop_renames(9)
    r = iso.run("rename", old, new, env=_FAST_VERIFY)
    assert r.returncode != 0 and "did NOT land" in r.stderr

    # LINK 2 — two stable monitor passes: the healer must heal the TITLE, never
    # revert the mapping. (Pre-fix this is where the name went back to OLD.)
    now = time.time()
    iso.run("monitor", "--once", env={"CCT_REAP": "off", "CCT_TEST_MON_NOW": str(now)}, timeout=40)
    r2 = iso.run(
        "monitor",
        "--once",
        env={"CCT_REAP": "off", "CCT_TEST_MON_NOW": str(now + 30)},
        timeout=40,
    )
    assert "stale-title" in r2.stderr and "mapping KEPT" in r2.stderr
    assert os.path.isfile(iso.mapping_path(new))
    assert not os.path.isfile(iso.mapping_path(old))
    assert new in iso.live_sessions() and old not in iso.live_sessions()

    # LINK 3 — the name still resolves to the SAME conversation, and the OLD
    # name refuses with a pointer instead of handing back a blank session.
    r3 = iso.run(new, "--detach", check=0)
    assert "live" in r3.stderr
    assert iso.read_mapping(new)["uuid"] == uuid  # history intact, not forked
    # In THIS state the old name is also the live session's current in-TUI title
    # (that is the whole defect), so the live-title arm catches it first and
    # names the same session; the former-name arm covers the state after the
    # title does land (test_rni_int_03). Either way: refused, with a pointer.
    r4 = iso.run(old, "--detach")
    assert r4.returncode == 3 and new in r4.stderr and "LIVE session" in r4.stderr
    assert not os.path.isfile(iso.mapping_path(old))  # no impostor was created
