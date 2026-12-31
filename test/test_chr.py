"""CHR section — CHANNEL-REFUSAL (#44 human-send canon; TEST_SPEC §29).

Incident 2026-07-28: on the mac, 'user' is BOTH the linux ssh-alias and the
human channel, so agents typing `cct send user <msg>` (meaning a host, ':name'
omitted) DM-spammed USER's real Telegram overnight. Plain `cct send <channel>`
now REFUSES (exit 2) before any delivery — reaching a human channel takes the
conscious verbs send-human/dm. host:name routing and session sends unaffected.
"""

import json

import pytest

pytestmark = pytest.mark.integration

CH = {"CCT_CHANNELS": "user,human"}  # the incident shape: a host-alias channel


def bus(iso, kind=None):
    recs = [json.loads(ln) for ln in iso.bus_lines()]
    return [r for r in recs if kind is None or r.get("kind") == kind]


def test_chr_01_plain_send_to_channel_refuses_undelivered(iso):
    # the money assert: `cct send user <msg>` -> exit 2 + the send-human hint,
    # and NOTHING reaches the channel (no bus record of any kind).
    r = iso.run("send", "user", "routine status ping", env=CH)
    assert r.returncode == 2
    assert "human channel" in r.stderr and 'use: cct send-human "<msg>"' in r.stderr
    assert bus(iso) == []  # refused BEFORE any delivery/bus write


def test_chr_02_send_human_still_delivers(iso):
    # window form: the legacy positional maps to the canonical to='human' (SHV-2)
    iso.run("send-human", "user", "deliberate human ping", env=CH, check=0)
    recs = bus(iso, "dm")
    assert len(recs) == 1 and recs[0]["to"] == "human"
    assert recs[0]["text"] == "deliberate human ping"


def test_chr_03_dm_alias_still_delivers(iso):
    # deprecated alias keeps working (VER-06 warn is the deprecations module's
    # concern; delivery must be unaffected here).
    iso.run("dm", "user", "alias ping", env=CH, check=0)
    recs = bus(iso, "dm")
    assert len(recs) == 1 and recs[0]["to"] == "human"


def test_chr_04_host_colon_name_routes_as_session_send(iso):
    # `cct send user:worker <msg>` is a REMOTE SESSION send (RMT-01): the guard
    # must not fire on host:name even when the host half equals a channel name.
    r = iso.run(
        "send", "user:worker", "remote task", env={**CH, "CCT_SSH": iso.ssh_recorder()}, check=0
    )
    assert "human channel" not in r.stderr
    assert bus(iso, "dm") == []  # nothing DM'd — it went down the remote path


def test_chr_05_plain_session_send_unaffected(iso):
    name = iso.name("chr5")
    iso.run(name, "--detach", "--new", env=CH, check=0)
    iso.wait_ready(name)
    r = iso.run("send", name, "normal agent send", env=CH, check=0)
    assert "human channel" not in r.stderr
    recs = bus(iso, "send")
    assert len(recs) == 1 and recs[0]["to"] == name


def test_chr_07_keystone_the_hint_names_a_working_command(iso):
    # KEYSTONE (links commit 1 <-> commit 2, the co-deploy contract): the exact
    # command the refusal hint teaches — `cct send-human "<msg>"` — must
    # SUCCEED and deliver to='human'. The refusal never teaches a failing verb.
    r = iso.run("send", "user", "accident", env=CH)
    assert r.returncode == 2 and 'use: cct send-human "<msg>"' in r.stderr
    iso.run("send-human", "the taught form works", env=CH, check=0)
    recs = bus(iso, "dm")
    assert len(recs) == 1 and recs[0]["to"] == "human"
    assert recs[0]["text"] == "the taught form works"


def test_chr_06_default_channels_also_guarded_and_case_slugged(iso):
    # generality: every configured channel refuses under plain send (default
    # set incl. 'updates'), and the slugged form ('USER' -> user) can't sneak by.
    r = iso.run("send", "updates", "status")
    assert r.returncode == 2 and 'use: cct send-human "<msg>"' in r.stderr
    r2 = iso.run("send", "USER", "shouty", env=CH)
    assert r2.returncode == 2
    assert bus(iso) == []


def test_chr_train63_long_send_human_clips_the_item_not_the_delivery(iso):
    from cct import items

    iso.run("send-human", "x" * 3000, env=CH, check=0)
    recs = bus(iso, "dm")
    assert len(recs) == 1 and len(recs[0]["text"]) == 3000  # the bus row keeps the full text
    (rec,) = items.rows(iso.cfg)
    assert len(rec["text"]) <= items.TEXT_MAX and rec["text"].endswith("…")


def test_chr_train63_high_is_carried_on_the_item_and_absent_when_plain(iso):
    from cct import items

    iso.run("send-human", "--high", "urgent", env=CH, check=0)
    iso.run("send-human", "calm", env=CH, check=0)
    by_text = {r["text"]: r for r in items.rows(iso.cfg)}
    assert by_text["urgent"]["high"] is True
    assert not by_text["calm"].get("high")
