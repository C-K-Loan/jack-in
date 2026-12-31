"""BRC section — broadcast (TEST_SPEC §7). Sequential through the SAME global
throttle; never parallel (the dashboard-bypass anti-pattern)."""

import json
from datetime import datetime

import pytest
from conftest import wait_for

pytestmark = pytest.mark.integration

SEND_ENV = {
    "CCT_SEND_SETTLE_TIMEOUT": "8",
    "CCT_SEND_TOTAL_TIMEOUT": "12",
    "CCT_SEND_VERIFY_TIMEOUT": "3",
    "CCT_SEND_TRANSPORT": "scrape",
}


def spawn(iso, suffix, wait=True, fleet=None, **env):
    name = iso.name(suffix)
    args = [name, "--detach", "--new"]
    if fleet:
        iso.repo(fleet.replace(iso.name(""), "") if fleet.startswith("cctt") else fleet)
        args += ["--fleet", fleet]
    iso.run(*args, env=env or None, check=0)
    if wait:
        iso.wait_ready(name)
        wait_for(lambda: "Renamed to:" in iso.pane_text(name), desc="titler")
    return name


def bcast(iso, *args, throttle="0", timeout=60):
    return iso.run(
        "broadcast",
        *args,
        env={**SEND_ENV, "CCT_SEND_THROTTLE": throttle},
        check=None,
        timeout=timeout,
    )


def sends(iso):
    return [json.loads(l) for l in iso.bus_lines() if '"kind": "broadcast"' in l]


def test_brc_cov_spawn_helper_nowait(iso):
    # exercise the spawn() helper's wait=False branch (27->30): it returns the
    # name WITHOUT polling readiness/titler.
    name = spawn(iso, "nowait", wait=False)
    assert name == iso.name("nowait")


def test_brc_01_fleet_members_each_receive(iso):
    fleet = iso.name("flt")
    iso.repo("flt")
    a = spawn(iso, "flt-dev", fleet=fleet)
    b = spawn(iso, "flt-test", fleet=fleet)
    r = bcast(iso, "--fleet", fleet, "standup in 5")
    assert r.returncode == 0
    recs = sends(iso)
    assert {r["to"] for r in recs} == {a, b}
    assert all(r["kind"] == "broadcast" and r["text"] == "standup in 5" for r in recs)


def test_brc_02_distinct_panes_do_not_pay_each_others_gap(iso):
    """#99 PR-2 INVERTS the old BRC-02 ("sequential through throttle": three members typed
    >= 2 s apart at gap 1). That spread was the DEFECT: the min-gap was global and slept under
    the fleet's only injection lock, so a 10-fanout paid 9 gaps (70 s median measured). The gap
    is per PANE now and slept before the lock, so three members are typed within ONE gap of
    each other; the same-pane half of the contract stays pinned in SND-14 (three sends to one
    pane at gap 1 still spread >= 2 s). Fix-revert (global stamp under the lock) puts the spread
    back at >= 8 s here."""
    a = spawn(iso, "alpha")
    b = spawn(iso, "bravo")
    c = spawn(iso, "charlie")
    r = bcast(iso, a, b, c, "go", throttle="4")  # 4 s min-gap: the old code spreads >= 8 s
    assert r.returncode == 0
    rows = sends(iso)
    assert len(rows) == 3

    # MEASURED ON typed_ts, NOT ts (the old case's fix, kept): `ts` is a COMPLETION time and
    # carries each send's verify duration, which can skew the spread either way.
    typed = sorted(datetime.strptime(x["typed_ts"], "%Y-%m-%dT%H:%M:%SZ") for x in rows)
    assert (typed[-1] - typed[0]).total_seconds() < 4, [t.isoformat() for t in typed]

    # AND THE TWO FIELDS MEAN DIFFERENT THINGS, pinned so a later reader cannot collapse them:
    # every row typed at or before it completed.
    for x in rows:
        t = datetime.strptime(x["typed_ts"], "%Y-%m-%dT%H:%M:%SZ")
        done = datetime.strptime(x["ts"], "%Y-%m-%dT%H:%M:%SZ")
        assert t <= done, (x["typed_ts"], x["ts"])


def test_brc_03_one_dead_target_does_not_abort(iso):
    a = spawn(iso, "liveone")
    dead = iso.name("deadone")
    iso.write_mapping(dead, uuid="")  # dormant, no uuid -> unsendable
    b = spawn(iso, "livetwo")
    r = bcast(iso, a, dead, b, "msg")
    assert r.returncode == 3  # non-zero: a target failed
    tos = {x["to"] for x in sends(iso)}
    assert a in tos and b in tos  # the live ones still got it
    assert dead not in tos
    assert "1 failed" in r.stderr


def test_brc_04_all_excludes_grid_and_self(iso):
    a = spawn(iso, "one")
    b = spawn(iso, "two")
    grid = iso.name("view-grid")
    iso.raw_session(grid)
    # run broadcast AS a itself so self-exclusion is exercised
    r = iso.run_in(
        a,
        "broadcast",
        "--all",
        "hey all",
        env={**SEND_ENV, "CCT_SEND_THROTTLE": "0"},
        check=None,
        timeout=60,
    )
    assert r.returncode == 0
    tos = {x["to"] for x in sends(iso)}
    assert b in tos
    assert a not in tos  # no self-broadcast loop
    assert grid not in tos  # -grid excluded


def test_brc_05_tag_targeting_and_empty_error(iso):
    a = spawn(iso, "tagged")
    iso.run("tag", a, "+urgent", check=None)  # tag may not exist yet
    # if tag subcommand isn't ported, set the tag directly in the mapping
    import cct.mapping as m

    m.set_fields(iso.cfg, a, tags=["urgent"])
    r = bcast(iso, "--tag", "urgent", "tagged msg")
    assert r.returncode == 0
    assert {x["to"] for x in sends(iso)} == {a}
    # empty target set -> error, not silence
    r2 = bcast(iso, "--tag", "nonexistent", "noone")
    assert r2.returncode != 0


def test_brc_06_dormant_default_skip_wake_opt_in(iso):
    fleet = iso.name("flt")
    iso.repo("flt")
    live = spawn(iso, "flt-dev", fleet=fleet)
    dormant, _ = _dormant_member(iso, fleet, "flt-test")
    r = bcast(iso, "--fleet", fleet, "hi")
    assert r.returncode == 0
    assert "skipping" in r.stderr and dormant in r.stderr
    assert {x["to"] for x in sends(iso)} == {live}  # dormant skipped

    r2 = bcast(iso, "--fleet", fleet, "--wake", "wake up")
    tos = {x["to"] for x in sends(iso)}
    assert dormant in tos  # --wake resumed + delivered


def _dormant_member(iso, fleet, suffix):
    name = iso.name(suffix)
    repo = iso.repo("flt")
    uuid, _ = iso.seed_transcript(repo)
    iso.write_mapping(name, uuid=uuid, cwd=repo, fleet=fleet)
    return name, uuid
