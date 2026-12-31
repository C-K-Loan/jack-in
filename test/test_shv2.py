"""SHV section — SEND-HUMAN v2, channel-less (#44 human-send canon; TEST_SPEC §30).

USER ruling 2026-07-28: the 'user' channel retires; `cct send-human "<msg>"` is
the canonical human verb (to='human', old blocking/DM semantics + notify hook),
`--fyi` routes to='projects'. NO channel positional in the forward contract;
a recognized channel positional maps-with-warn during the deprecation window.
`cct dm` is a VER-06 deprecated alias. Downstream (tracker 9c1f029, deployed)
forwards both to='human' and legacy to='user'; our gate proves only what WE emit.
"""

import json
import os

import pytest

from cct import deprecations

pytestmark = pytest.mark.integration


def bus(iso, kind=None):
    recs = [json.loads(ln) for ln in iso.bus_lines()]
    return [r for r in recs if kind is None or r.get("kind") == kind]


def test_shv_01_channel_less_send_human_emits_to_human(iso):
    r = iso.run("send-human", "decision needed: ship now?", check=0)
    recs = bus(iso, "dm")
    assert len(recs) == 1 and recs[0]["to"] == "human"
    assert recs[0]["text"] == "decision needed: ship now?"
    assert "deprecated" not in r.stderr  # the forward form warns about NOTHING


def test_shv_02_fyi_routes_to_projects(iso):
    iso.run("send-human", "--fyi", "nightly run green", check=0)
    recs = bus(iso, "dm")
    assert len(recs) == 1 and recs[0]["to"] == "projects"
    assert recs[0]["priority"] == "normal"


def test_shv_03_high_composes_with_fyi(iso):
    iso.run("send-human", "--high", "prod down", check=0)
    assert bus(iso, "dm")[-1]["priority"] == "high"
    iso.run("send-human", "--high", "--fyi", "urgent fyi", check=0)
    rec = bus(iso, "dm")[-1]
    assert rec["to"] == "projects" and rec["priority"] == "high"


def test_shv_04_dm_is_a_ver06_alias_with_parity(iso):
    # `cct dm "<msg>"` warns (naming send-human + the removal version) and
    # delivers identically — deprecation NEVER rejects during its ramp.
    r = iso.run("dm", "quick question", check=0)
    warning = deprecations.resolve("dm")[1]  # the removal version of the running version line
    assert "deprecated" in r.stderr and "send-human" in r.stderr and warning in r.stderr
    rec = bus(iso, "dm")[-1]
    assert rec["to"] == "human" and rec["text"] == "quick question"


def test_shv_05_window_maps_user_and_projects_positionals(iso):
    # the deprecation window: explicit legacy positionals work-with-warn and
    # MAP — 'user' -> the human DM, 'projects' -> the FYI feed.
    env = {"CCT_CHANNELS": "user,projects"}
    r = iso.run("send-human", "user", "blocking ask", env=env, check=0)
    assert "channel positional 'user' is deprecated" in r.stderr
    assert bus(iso, "dm")[-1]["to"] == "human"
    r2 = iso.run("send-human", "projects", "status line", env=env, check=0)
    assert "channel positional 'projects' is deprecated" in r2.stderr
    rec = bus(iso, "dm")[-1]
    assert rec["to"] == "projects" and rec["text"] == "status line"


def test_shv_06_refusal_and_window_coexist(iso):
    # INTERACTION with CHANNEL-REFUSAL (commit 1): while 'user' stays a
    # configured channel, plain `send user` still REFUSES and `send-human user`
    # still maps-with-warn — both eras of muscle memory land safely.
    env = {"CCT_CHANNELS": "user,human"}
    r = iso.run("send", "user", "oops meant a host", env=env)
    assert r.returncode == 2 and bus(iso) == []
    iso.run("send-human", "user", "deliberate", env=env, check=0)
    assert bus(iso, "dm")[-1]["to"] == "human"


def test_shv_07_empty_and_no_message_refused(iso):
    r = iso.run("send-human")
    assert r.returncode == 1 and "usage" in r.stderr
    r2 = iso.run("send-human", "   ")
    assert r2.returncode == 1
    assert bus(iso) == []


def test_shv_09_send_itself_refuses_a_channel_the_legacy_dm_verb_still_works(iso):
    """REWRITTEN (architect ruling 2026-08-03). THE PREVIOUS PIN WAS THE BUG.

    It asserted that messaging.send() still routed a channel-named target to
    dm(), and called that intentional — "reachable via broadcast explicit
    names". That fall-through was a SECOND SILENT DOOR into the human feed:
    #44's refusal lived only in cmd_send, so `cct broadcast human "<msg>"`
    delivered with rc 0 and no warning — the exact incident #44 was raised to
    make structurally impossible. A guard with a second door is not a guard, so
    the gate moved INTO send() and this pin now asserts the refusal. Left
    explicit so nobody rediscovers it the hard way.

    The LEGACY LIBRARY VERB is untouched: dm() still delivers and still
    validates its channel until its 1.3.0 removal — the door that closed is the
    one nobody chose consciously.
    """
    from cct import messaging
    from cct.errors import EXIT_BLOCKED, CctError
    from cct.resolve import World

    cfg = iso.cfg  # sandbox defaults: channels = human, updates
    cfg.ensure_dirs()
    world = World(cfg)
    before = len(iso.bus_lines())
    with pytest.raises(CctError) as e:
        messaging.send(cfg, world, "human", "via the internal fall-through")
    assert "is a human channel" in str(e.value) and e.value.exit_code == EXIT_BLOCKED
    assert len(iso.bus_lines()) == before  # refused BEFORE any bus write

    # the conscious verbs are unaffected — legacy dm() still delivers...
    assert messaging.dm(cfg, world, "human", "the legacy library verb") == 0
    rec = bus(iso, "dm")[-1]
    assert rec["to"] == "human" and rec["text"] == "the legacy library verb"
    # ...and still validates its channel
    with pytest.raises(CctError) as e2:
        messaging.dm(cfg, world, "nosuch", "x")
    assert "unknown channel" in str(e2.value)


def test_shv_10_canonical_label_recognized_when_not_a_configured_channel(iso):
    # UNION-PIN (b8e1355 reviewer finding, folded here): the deprecation-window
    # positional must recognize the CANONICAL labels even on a host whose
    # CCT_CHANNELS excludes them (relay hosts with their own channel names) —
    # `set(cfg.channels) | {"human", "projects"}` is otherwise 100%-covered but
    # NON-FALSIFIABLE, since every other test runs with 'human' configured.
    # The BODY assert is the falsifying one: with the union dropped, to= stays
    # 'human' anyway (send_human's default) while the unrecognized label is NOT
    # stripped and LEAKS INTO THE MESSAGE a human reads.
    # FIX-REVERT: drop the union -> text == 'human union pin body' -> RED.
    env = {"CCT_CHANNELS": "ops,alerts"}
    iso.run("send-human", "human", "union pin body", env=env, check=0)
    recs = [json.loads(ln) for ln in iso.bus_lines()]
    assert len(recs) == 1, recs
    assert recs[0]["to"] == "human"
    assert recs[0]["text"] == "union pin body"  # positional STRIPPED, body intact
    iso.run("send-human", "projects", "fyi body", env=env, check=0)
    fyi = [json.loads(ln) for ln in iso.bus_lines()][-1]
    assert (fyi["to"], fyi["text"]) == ("projects", "fyi body")


def test_shv_10_the_incident_itself_broadcast_to_a_channel_refuses_silently_no_more(iso):
    """THE MONEY PIN — the #44 incident shape, reproduced end to end.

    `cct broadcast human "<msg>"` used to reach broadcast.py -> send() -> dm()
    and DELIVER: rc 0, a bus record, a "dm logged" line, and no refusal anywhere
    — a human DM that nobody consciously asked for. The incident was the SILENT
    delivery, so all three are pinned: it REFUSES (exit 2), it writes NOTHING to
    the bus, and it fires NO notify hook.

    FIX-REVERT: restore the `if target in cfg.channels: return dm(...)`
    fall-through in messaging.send() -> delivery comes back -> RED.
    """
    before = len(iso.bus_lines())
    r = iso.run("broadcast", "human", "a DM nobody asked for", timeout=30)
    out = r.stdout + r.stderr
    # EXIT CODE, precisely: the GATE raises EXIT_BLOCKED (2) — pinned at the API
    # in shv_09, and `cct send human` exits 2 — but broadcast AGGREGATES, and its
    # contract is "0 if not failed_targets else 3" for any failing target. So the
    # boundary code here is 3, not 2; what matters is that it is NON-ZERO, names
    # the refusal, and delivered nothing. (Making broadcast surface 2 would mean
    # special-casing one error inside its aggregate — a change to broadcast's
    # exit contract, which this unit was not asked to make.)
    assert r.returncode == 3, out  # broadcast's aggregate failure code, never 0
    assert "is a human channel" in out and "send-human" in out  # names the conscious verb
    assert "0 ok, 1 failed" in out  # and reports it as a FAILED target, not a delivery
    assert len(iso.bus_lines()) == before  # ZERO bus write
    assert not os.path.exists(iso.cfg.inbox_items_dir)  # ZERO inbox items — no human reached
    assert "logged to" not in out and "RECORDED" not in out  # no delivery claim of any kind

    # the guard is the SAME for every channel label, not a human-only special case
    r2 = iso.run("broadcast", "updates", "same shape, other label", timeout=30)
    assert r2.returncode != 0 and "is a human channel" in (r2.stdout + r2.stderr)
    assert len(iso.bus_lines()) == before

    # and a REAL fan-out target is untouched by the gate (it fails for its own
    # reason — unknown session — not by being mistaken for a channel)
    r3 = iso.run("broadcast", "no-such-session-xyz", "still routed normally", timeout=30)
    assert "is a human channel" not in (r3.stdout + r3.stderr)

    # the DIRECT verb still exits 2 (EXIT_BLOCKED) — the fast-path cmd_send kept
    r4 = iso.run("send", "human", "direct", timeout=30)
    assert r4.returncode == 2 and "is a human channel" in (r4.stdout + r4.stderr)
