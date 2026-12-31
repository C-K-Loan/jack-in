"""RNI R4/R5 — a renamed agent stays ADDRESSABLE (TEST_SPEC §37).

Two symptoms USER reported after the rename incidents, and they are the same
root cause seen from two sides. "HB display disappeared": the heartbeat state
FILE is swept correctly and `_hb-status <new>` renders — but the BEATER was
launched with a NAME in its argv and kept using it, so after a rename every
`cct send <old>` exited 3, the agent stopped being kicked, and when the
heartbeat finally expired its tombstone was written back under the DEAD name
while the live-looking row sat under the new one. "Agents could not reach
renamed agents": the direct send path was always fine for a LIVE target — what
was not fine is that R1/R2 are what keep the new name attached to the session
at all, so without them there was no reachable name to send to.

A ♥ still counting down while nothing is delivered is worse than no ♥ at all,
so the beater is the fix and the delivery is the assertion.
"""

import json
import os
import time

import pytest
from conftest import wait_for
from test_br import spawn

from cct import heartbeat, ids
from cct.errors import CctError

pytestmark = pytest.mark.integration

# scrape transport + short timeouts: the same tuning test_hb.py uses so a beat
# lands inside a test's patience rather than the production 6s throttle.
BEAT_ENV = {
    "CCT_SEND_THROTTLE": "0",
    "CCT_SEND_SETTLE_TIMEOUT": "6",
    "CCT_SEND_TOTAL_TIMEOUT": "9",
    "CCT_SEND_VERIFY_TIMEOUT": "2",
    "CCT_SEND_TRANSPORT": "scrape",
}
FAST_VERIFY = {"CCT_RENAME_VERIFY_TIMEOUT": "5"}


def hb_file(iso, name):
    return os.path.join(iso.cfg.hb_dir, name + ".json")


def beats(iso, uuid):
    return [x["text"] for x in iso.dummy_received(uuid) if "[heartbeat]" in x["text"]]


def stop_hb(iso, name):
    iso.run_in(name, "heartbeat", "--stop", check=None)


# ── R4 — the satellites, and the beater that addresses them ───────────────
def test_rni_04_heartbeat_follows_the_rename_and_still_renders(iso):
    # The symptom USER named. The state file must live under the NEW name and the
    # tmux status-bar contract must render it there — USER's ~/.tmux.conf calls
    # `cct _hb-status #{session_name}`, so the file has to be where the CURRENT
    # name says it is.
    old, _uuid = spawn(iso, "r04")
    iso.run_in(old, "heartbeat", "ping", "2s", "120s", env=BEAT_ENV, check=0)
    assert os.path.isfile(hb_file(iso, old))
    assert iso.run("_hb-status", old).stdout.startswith("♥")  # renders before

    new = iso.name("r04-new")
    iso.run("rename", old, new, env=FAST_VERIFY, check=0)

    assert os.path.isfile(hb_file(iso, new)) and not os.path.exists(hb_file(iso, old))
    assert iso.run("_hb-status", new).stdout.startswith("♥")  # ...and after
    assert iso.run("_hb-status", old).stdout == ""  # nothing left under the dead name
    stop_hb(iso, new)


def test_rni_04b_the_beater_keeps_kicking_across_a_rename(iso):
    # THE REAL DEFECT. The file move above always worked; the beater is what
    # went silent, because its target was a NAME captured at arm time.
    old, uuid = spawn(iso, "r04b")
    iso.run_in(old, "heartbeat", "ping", "1s", "90s", env=BEAT_ENV, check=0)
    wait_for(lambda: beats(iso, uuid), timeout=12, desc="a beat BEFORE the rename")
    before = len(beats(iso, uuid))

    new = iso.name("r04b-new")
    iso.run("rename", old, new, env=FAST_VERIFY, check=0)
    # the SAME conversation keeps receiving: uuid is rename-proof, the name is not
    wait_for(
        lambda: len(beats(iso, uuid)) > before,
        timeout=20,
        desc="a beat AFTER the rename (the beater followed the name)",
    )
    stop_hb(iso, new)


def test_rni_04c_the_tombstone_lands_under_the_current_name(iso):
    # An expiring beater used to write its tombstone back under the DEAD name,
    # resurrecting a row for a session that no longer answers to it while the
    # live-looking state sat under the new one.
    old, _uuid = spawn(iso, "r04c")
    iso.run_in(old, "heartbeat", "ping", "1s", "3s", env=BEAT_ENV, check=0)
    new = iso.name("r04c-new")
    iso.run("rename", old, new, env=FAST_VERIFY, check=0)

    def expired_at(n):
        # the state file exists from arm time and is rewritten tmp+rename, so a
        # reader never sees it absent or half-written — only without the key yet.
        with open(hb_file(iso, n)) as fh:
            return json.load(fh).get("expired_at")

    tomb = wait_for(lambda: expired_at(new), timeout=20, desc="the tombstone under the NEW name")
    assert tomb and not os.path.exists(hb_file(iso, old))


def test_rni_04d_current_name_resolver_arms(iso):
    # no identity -> the argv name (a legacy beater, or one armed pre-R4);
    # an identity with no record -> same fallback; a real record -> its name.
    name, _uuid = spawn(iso, "r04d")
    cid = iso.read_mapping(name)["cct_uuid"]
    assert heartbeat._current_name(iso.cfg, "", name) == name
    assert heartbeat._current_name(iso.cfg, "no-such-cct-uuid", name) == name
    assert heartbeat._current_name(iso.cfg, cid, "stale-argv-name") == name


def test_rni_04e_a_schema_forward_record_falls_back_instead_of_killing_the_beater(iso):
    """F2: "never an error" has to mean NEVER, including VER-03's forward-refuse.

    ``ids.load_record`` runs ``schema.check``, which RAISES on a record written by
    a NEWER cct. Every other reader of that record is a one-shot command that can
    afford to die loudly; the beater is not — its window is HOURS, so it is the
    child most likely to straddle a deploy, and an exception here kills a
    heartbeat mid-duration for a reason that has nothing to do with heartbeats.
    The resolver's whole contract is "resolve if you can, otherwise use the name
    you were launched with", and a forward record is simply a can't.
    """
    from cct import schema

    name = iso.name("r04e")
    rec = iso.write_id_record(name, schema=schema.KNOWN["identity"] + 1)
    # the refusal is REAL: prove the raise exists before asserting it is caught,
    # or this passes for the wrong reason the day schema.check stops refusing.
    with pytest.raises(CctError, match="identity artifact is schema 3"):
        ids.load_record(iso.cfg, rec["cct_uuid"])
    assert heartbeat._current_name(iso.cfg, rec["cct_uuid"], "argv-name") == "argv-name"


# ── R5 — reachability ──────────────────────────────────────────────────────
def test_rni_05_send_reaches_the_new_name_immediately(iso):
    old, uuid = spawn(iso, "r05")
    new = iso.name("r05-new")
    iso.run("rename", old, new, env=FAST_VERIFY, check=0)
    iso.run("send", new, "reachable-now", env=BEAT_ENV, check=0)
    wait_for(
        lambda: any("reachable-now" in x["text"] for x in iso.dummy_received(uuid)),
        timeout=15,
        desc="delivery to the NEW name",
    )


def test_rni_05b_the_old_name_refuses_rather_than_silently_dropping(iso):
    # The other half of "could not reach": a send to the dead name must be a
    # LOUD non-zero, never a rc-0 that looks delivered to a calling agent.
    old, _uuid = spawn(iso, "r05b")
    new = iso.name("r05b-new")
    iso.run("rename", old, new, env=FAST_VERIFY, check=0)
    r = iso.run("send", old, "into-the-void", env=BEAT_ENV)
    assert r.returncode != 0


def test_rni_05c_reachable_through_a_healer_drift_window(iso):
    # The incident's shape: the in-TUI title never landed, so the pane still
    # says OLD and MON-08 gets its two stable passes. R2 keeps the mapping, so
    # the NEW name stays the address the whole way through.
    old, uuid = spawn(iso, "r05c")
    new = iso.name("r05c-new")
    iso.drop_renames(9)  # the in-TUI half is swallowed: the title stays OLD
    assert iso.run("rename", old, new, env={"CCT_RENAME_VERIFY_TIMEOUT": "1"}).returncode == 3

    now = time.time()
    iso.run("monitor", "--once", env={"CCT_REAP": "off", "CCT_TEST_MON_NOW": str(now)}, timeout=40)
    r = iso.run(
        "monitor", "--once", env={"CCT_REAP": "off", "CCT_TEST_MON_NOW": str(now + 30)}, timeout=40
    )
    assert "mapping KEPT" in r.stderr

    iso.run("send", new, "still-reachable", env=BEAT_ENV, check=0)
    wait_for(
        lambda: any("still-reachable" in x["text"] for x in iso.dummy_received(uuid)),
        timeout=15,
        desc="delivery AFTER the drift window",
    )
