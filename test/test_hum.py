"""HUM section — dm / send-human / channels / notify (TEST_SPEC §6)."""

import json

import pytest

pytestmark = pytest.mark.integration


def bus(iso, kind=None):
    recs = [json.loads(l) for l in iso.bus_lines()]
    return [r for r in recs if kind is None or r.get("kind") == kind]


def test_hum_01_deprecation_window_maps_channel_positionals(iso):
    # SHV-2 REWRITE (was: channel validation): the forward contract is
    # CHANNEL-LESS; during the window an explicit channel positional maps
    # ('projects' -> FYI feed, everything else -> the human DM) with a warn.
    r = iso.run("dm", "human", "hi", check=0)
    assert "deprecated" in r.stderr  # VER-06 dm alias + window warn
    r2 = iso.run("dm", "updates", "fyi", check=0)
    assert "channel positional 'updates' is deprecated" in r2.stderr
    assert [x["to"] for x in bus(iso, "dm")] == ["human", "human"]
    # an UNRECOGNIZED first word is message text now, never an error
    iso.run("send-human", "nosuch", "x", check=0)
    assert bus(iso, "dm")[-1]["to"] == "human" and bus(iso, "dm")[-1]["text"] == "nosuch x"
    # profile channels (alex,projects) and the CANONICAL labels both map
    remap = {"CCT_CHANNELS": "alex,projects"}
    iso.run("dm", "alex", "hey", env=remap, check=0)
    assert bus(iso, "dm")[-1]["to"] == "human"
    iso.run("dm", "human", "still maps", env=remap, check=0)  # canonical > cfg.channels
    assert bus(iso, "dm")[-1]["to"] == "human"
    iso.run("dm", "projects", "fyi item", env=remap, check=0)
    assert bus(iso, "dm")[-1]["to"] == "projects"


def test_hum_02_dm_writes_c1_no_tmux(iso):
    live_before = iso.live_sessions()
    iso.run("dm", "human", "a note", check=0)
    recs = bus(iso, "dm")
    assert len(recs) == 1
    r = recs[0]
    assert r["to"] == "human" and r["kind"] == "dm" and r["text"] == "a note"
    assert list(r.keys())[:7] == ["ts", "from", "to", "project", "priority", "kind", "text"]
    # IDN: dm rows carry provenance, and the architect ruled they do -- on-host human identity is
    # CONVENTION, not authentication, so the row records who vouched for it. Asserted as the ONLY
    # permitted tail WITH its value, rather than relaxed to a bare prefix: a second unexpected key
    # still fails here, which is the half a prefix check alone would give away.
    assert list(r.keys())[7:] == ["provenance"]
    assert r["provenance"] in (
        "established", "validated", "env-asserted", "bridged", "claimed", "unknown",
    )  # fmt: skip
    assert iso.live_sessions() == live_before  # zero tmux interaction


def test_hum_04_high_priority(iso):
    iso.run("dm", "--high", "human", "urgent", check=0)
    assert bus(iso, "dm")[0]["priority"] == "high"


def test_hum_05_legacy_channel_positional_emits_to_human(iso):
    # SHV-2 REWRITE (was: byte-compat with the old label): `dm <old channel>`
    # window-maps to the CANONICAL to='human' — the bridge (9c1f029)
    # forwards both new 'human' and the older records, so the forward path
    # emits ONLY the canonical label. C1 record shape itself is unchanged.
    r = iso.run(
        "dm",
        "--high",
        "alex",
        "need decision: ship now?",
        env={"CCT_CHANNELS": "alex,projects"},
        check=0,
    )
    rec = bus(iso, "dm")[0]
    assert rec["to"] == "human" and rec["kind"] == "dm" and rec["priority"] == "high"
    # exact serialization matches how log_message writes it (default separators)
    line = iso.bus_lines()[-1]
    assert line == json.dumps(rec)  # byte-identical round-trip
    assert '"to": "human"' in line


def test_send_human_channel_less_is_the_forward_form(iso):
    # SHV-2 REWRITE (was: channel positional): the canonical verb needs NO channel.
    iso.run("send-human", "milestone shipped", check=0)
    assert bus(iso, "dm")[0]["to"] == "human"


def test_hum_06_dm_relay_origin_attribution(iso):
    # #46 RELAY-ATTR: a relay-hop dm (CCT_SEND_ORIGIN set) attributes to the
    # ORIGIN, never to the relay host's CCT_HUMAN; without an origin the #28
    # bare-human label still applies.
    iso.run(
        "dm",
        "human",
        "from the deputy",
        env={"CCT_HUMAN": "alex", "CCT_SEND_ORIGIN": "mac-deputy@mac"},
        check=0,
    )
    recs = bus(iso, "dm")
    assert recs[-1]["from"] == "mac-deputy@mac"
    # SND-ORIGIN: a hand-typed dm is a HUMAN send, which now means a controlling terminal and no
    # agent-runtime marker. A plain iso.run() is indistinguishable from the detached helper this
    # unit exists to catch, so it correctly stamps unknown-agent.
    iso.run_as_human("dm", "human", "typed by hand", check=0, human="alex")
    assert bus(iso, "dm")[-1]["from"] == "alex"
