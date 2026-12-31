"""IDN section — sender identity is DERIVED, and an underived name is visibly marked (§69).

The defect: the identity ladder's FIRST rung read `cfg.env.get("TMUX_PANE")` — an input the sender
owns — so `TMUX_PANE=%4` returned another agent's session name at verdict=RESOLVED. Measured from
a live pane with the label computed and nothing sent. That rung fed `agent-status`, the rename
self-checks, fleet, broadcast's sender, the tracker session header and heartbeat, so a forged word
was a write into another agent's RECORD, not merely a bus mislabel.

TIERS: the PREDICATE is tested as a pure function over `Signals`, because that is what it is and a
table is the honest shape for a six-case decision. The PLUMBING (which signals get gathered, and
what the ladder does with the answer) is tested through the real `self_session_id` and
`resolved_sender_prov` with the signal sources faked, so a rewiring that bypasses the predicate
goes red even though every predicate case still passes.
"""

import json
import os
import shutil
import socket
import types

import pytest

from cct import provenance
from cct.errors import CctError
from cct.lifecycle import SELF_BARE, SELF_RESOLVED, SELF_UNKNOWN
from cct.provenance import (
    BRIDGED,
    CLAIMED,
    ENV_ASSERTED,
    ESTABLISHED,
    FIT_MISMATCH,
    FIT_OK,
    UNKNOWN,
    VALIDATED,
    Signals,
)


def _require_ssh():
    """Assert the ssh CLIENT is present, with a message that names the dependency.

    IDN-08 and IDN-17 are the FIRST tests in this suite to invoke a REAL ssh binary
    (cct-rev-lastact): test_rmt.py mentions ssh 49 times and stubs every one, and conftest guards
    `sshd` but never the client. Without this, a box with no ssh fails IDN-08 as
    `assert '' == '127.0.0.1'` -- `_host_addrs` catches the OSError, returns an empty set, and
    nothing in the failure points at the missing binary. That is exactly the shape gate.sh's
    preflight exists to prevent, and the gate now probes for it too.

    ASSERTED, NOT SKIPPED. A skipif would leave this test's own statements uncovered and turn the
    100% floor red -- the SF-09 dead-guard trap, one unit earlier in this same stack.
    """
    assert shutil.which("ssh"), (
        "no `ssh` client on PATH: IDN-08/IDN-17 invoke `ssh -G` for real, because the bridge gate "
        "must resolve a host the way ssh will actually connect rather than through DNS. Install "
        "an ssh client, or run the gate on a host that has one."
    )


def _sig(anc="", verdict=SELF_BARE, env="", bridge="", fit="", cwd=""):
    return Signals(
        ancestry_name=anc,
        ancestry_verdict=verdict,
        env_name=env,
        bridge_host=bridge,
        origin_fit=fit,
        origin_cwd=cwd,
    )


# ── the predicate ───────────────────────────────────────────────────────────
def test_idn_01_ancestry_and_env_agreeing_is_established(iso):
    """IDN-01 [U] the 168-process case: agreement is byte-identical to the old ladder."""
    name, prov = provenance.decide(_sig(anc="me", verdict=SELF_RESOLVED, env="me"))
    assert (name, prov) == ("me", ESTABLISHED)


def test_idn_02_a_disagreeing_env_pane_is_refused_naming_both(iso):
    """IDN-02 [U] the forgery, refused — and the message must name BOTH identities.

    Naming both is the whole diagnostic value: from inside this function a forged TMUX_PANE and a
    miswired relay are the SAME observation, and only the two names together tell them apart.
    """
    with pytest.raises(CctError) as e:
        provenance.decide(_sig(anc="me", verdict=SELF_RESOLVED, env="victim"))
    msg = str(e.value)
    assert "me" in msg and "victim" in msg
    assert "TMUX_PANE" in msg  # names WHICH signal lied, not just that one did


def test_idn_03_a_disagreeing_claim_is_kept_but_cannot_be_established(iso):
    """IDN-03 [U] the RELAY shape: an explicit claim that disagrees is MARKED, never refused.

    CORRECTED AFTER THE GATE CAUGHT IT. This first asserted a REFUSAL, which would have broken
    every relayed send: #46 RELAY-ATTR is a standing ruling, pinned in test_snd_46's own prose --
    "origin outranks self_session_name: an IN-TMUX RELAYER forwarding on behalf of an origin
    attributes to the ORIGIN". That relayer is in a pane, so ancestry answers and its claim
    legitimately differs. My "0 of 219 live processes in the refusal set" census could not see it,
    because a relay is a TRANSIENT INVOCATION rather than a standing process.

    Nothing is given away, and this is what the test pins: the claim is kept as the identity but
    CANNOT reach ESTABLISHED. That is the shipped wording exactly -- no sender can OBTAIN
    ESTABLISHED PROVENANCE for an identity it cannot demonstrate.

    STILL REQUIRES THE ORDER-DEFECT FIX: grading the claim as CLAIMED rather than ESTABLISHED
    means knowing whether it AGREES with the derived identity, which is impossible if the claim
    returns before derivation runs. So arm idn-02 (restoring the short-circuit) is still killed
    here -- the short-circuit would return the claim with no grade to compare against.
    """
    name, prov = provenance.decide(_sig(anc="me", verdict=SELF_RESOLVED), claim="relay-origin@mac")
    assert (name, prov) == ("relay-origin@mac", CLAIMED)
    # and an AGREEING claim is redundant rather than degrading: it still reads ESTABLISHED
    assert provenance.decide(_sig(anc="me", verdict=SELF_RESOLVED), claim="me") == (
        "me",
        ESTABLISHED,
    )
    # a proven bridge upgrades the same disagreeing claim to BRIDGED, not to ESTABLISHED
    assert provenance.decide(
        _sig(anc="me", verdict=SELF_RESOLVED, bridge="host-b"), claim="peer@host-b"
    ) == ("peer@host-b", BRIDGED)


def test_idn_04_ancestry_silent_with_env_is_env_asserted_not_refused(iso):
    """IDN-04 [U] the legitimate detached-helper shape: accepted and MARKED, never refused.

    22 bus rows historically read the human's name this way. Refusing it would break work that
    functions today, and the point of provenance is that it does not have to be refused to be
    visible.
    """
    name, prov = provenance.decide(_sig(env="helper"))
    assert (name, prov) == ("helper", ENV_ASSERTED)


def test_idn_05_a_bare_claim_keeps_its_name_at_claimed_grade(iso):
    """IDN-05 [U] daemon-exec codex: a derived identity is UNACHIEVABLE, so the name is kept."""
    name, prov = provenance.decide(_sig(), claim="codex-worker")
    assert (name, prov) == ("codex-worker", CLAIMED)


def test_idn_06_no_signal_at_all_is_unknown(iso):
    """IDN-06 [U] the floor is a verdict, never a guess."""
    assert provenance.decide(_sig()) == ("", UNKNOWN)


def test_idn_08_a_bridged_claim_outranks_a_bare_one(iso):
    """IDN-08 [U] kernel socket state is stronger evidence than inherited residue."""
    name, prov = provenance.decide(_sig(bridge="host-b"), claim="peer@host-b")
    assert (name, prov) == ("peer@host-b", BRIDGED)
    # and without the proven hop the SAME claim is only CLAIMED
    assert provenance.decide(_sig(), claim="peer@host-b") == ("peer@host-b", CLAIMED)


# ── the bridge gate ─────────────────────────────────────────────────────────
def test_idn_08_the_bridge_compares_the_real_resolved_host_against_the_socket_peer(
    iso, monkeypatch
):
    """IDN-08 [U] the deciding comparison, with the RESOLVER REAL and only the socket faked.

    THE FIRST VERSION STUBBED `_alias_addrs` TO RETURN THE ADDRESS IT WAS ABOUT TO BE COMPARED
    WITH, so every statement ran and the discriminating operand was replaced by its desired value
    (cct-rev-lastact). That hid a blocker: the resolver called `getaddrinfo(alias)` on ssh CONFIG
    aliases, and this box's resolv.conf carries a search domain with a resolver that answers every
    name, so BOTH registered aliases resolved to 192.0.2.84 -- a genuine Tailscale peer matched
    NOTHING while a hop from ACME (192.0.2.84, not a cct host) matched whichever alias came first
    in the registry.

    WHAT IS REAL HERE: `_host_addrs` runs `ssh -G` for real, and the intersection is real. What is
    faked is the SOCKET PEER, because an end-to-end hop is not reachable from a test on this box
    (nothing listens on loopback 22, and the live sshd is uid 0 with an unreadable fd dir). I am
    naming that rather than implying a relay was watched to arrive.
    """
    # 127.0.0.1 AS THE REGISTERED HOST is what makes both operands real (cct-rev-lastact's
    # construction): `ssh -G 127.0.0.1` answers `hostname 127.0.0.1`, so the resolver runs for
    # real, and a real loopback socket makes the PEER real too. Only the sshd ancestor is stubbed,
    # because a pytest process genuinely has none -- and that is not the operand that failed.
    _require_ssh()
    monkeypatch.setattr(provenance, "_SSHD_UID", os.getuid())  # this test's listener is not root's
    monkeypatch.setattr("cct.remote.list_hosts", lambda cfg: ["127.0.0.1"])
    monkeypatch.setattr(provenance, "hop_sshd", lambda parents, pid, read=None: os.getpid())
    cfg = types.SimpleNamespace(env={})

    srv = socket.socket()
    try:
        srv.bind(("127.0.0.1", 0))
        srv.listen(1)
        cli = socket.create_connection(srv.getsockname())
        conn, _addr = srv.accept()
        try:
            # real ssh -G, real socket peer, real decode, real intersection
            assert provenance._bridge_host(cfg, "agent@127.0.0.1") == "127.0.0.1"
            # SHOULD-FIX 1: the claim's host must be the one the hop came FROM. A proven hop that
            # does not match the NAME corroborates nothing -- the old gate iterated the registry
            # and awarded BRIDGED on any match, so `agent@mac` over a hop from host-b read BRIDGED.
            monkeypatch.setattr("cct.remote.list_hosts", lambda cfg: ["127.0.0.1", "192.0.2.1"])
            assert provenance._bridge_host(cfg, "agent@192.0.2.1") == ""
        finally:
            conn.close()
            cli.close()
    finally:
        srv.close()

    # and the WILDCARD address corroborates nothing, which is the blocker's own shape
    monkeypatch.setattr(provenance, "_peer_addrs", lambda pid: {"192.0.2.84"})
    assert provenance._bridge_host(cfg, "agent@127.0.0.1") == ""


def test_idn_09_the_gate_refuses_before_it_costs_anything(iso, monkeypatch):
    """IDN-09 [U] a bare claim and an unregistered host are rejected BEFORE any IO.

    Ordered cheapest-first so a local send pays nothing, and asserted with a TRIPWIRE rather than
    by timing: `_ancestor_sshd` raises, so reaching it at all fails the test.
    """

    # A COUNTER, NOT A RAISING TRIPWIRE. A tripwire's body is unreachable whenever the code is
    # correct, so the coverage floor reports it as a dead line -- and worse, a tripwire that
    # CANNOT fire is indistinguishable from one that was never needed. The counter is asserted at
    # zero for the early refusals AND proven to reach one below, so the instrument is shown to
    # work in the same test that relies on it.
    reached = []

    monkeypatch.setattr("cct.remote.list_hosts", lambda cfg: ["mac", "host-b"])
    monkeypatch.setattr(
        provenance, "hop_sshd", lambda parents, pid, read=None: reached.append(1) or 0
    )
    cfg = types.SimpleNamespace(env={})
    assert provenance._bridge_host(cfg, "bare-name") == ""  # no @host to corroborate
    assert provenance._bridge_host(cfg, "agent@not-registered") == ""
    assert provenance._bridge_host(cfg, "") == ""
    # and `ssh localhost` is closed by construction: the box never registers ITSELF, so a
    # loopback hop names no registered host. No loopback spelling is enumerated anywhere.
    assert provenance._bridge_host(cfg, "agent@localhost") == ""
    assert reached == [], "the gate did IO before checking the claim's host"

    # THE INSTRUMENT CAN FIRE: a REGISTERED host gets past the claim checks and does reach the
    # walk. Without this the zero above would be unfalsifiable.
    monkeypatch.setattr("cct.remote.list_hosts", lambda cfg: ["mac"])
    assert provenance._bridge_host(cfg, "agent@mac") == ""  # walk returns 0 -> nothing proven
    assert reached == [1]

    # and past the claim checks, each IO step still refuses on its own: no sshd ancestor, then a
    # readable ancestor with no peer. Both are "nothing is proven", not "something is wrong".
    monkeypatch.setattr("cct.remote.list_hosts", lambda cfg: ["127.0.0.1"])
    monkeypatch.setattr(provenance, "hop_sshd", lambda parents, pid, read=None: 0)
    assert provenance._bridge_host(cfg, "agent@127.0.0.1") == ""
    monkeypatch.setattr(provenance, "hop_sshd", lambda parents, pid, read=None: os.getpid())
    monkeypatch.setattr(provenance, "_peer_addrs", lambda pid: set())
    assert provenance._bridge_host(cfg, "agent@127.0.0.1") == ""


# ── the plumbing: the ladder, the write verbs, the row ───────────────────────
def test_idn_10_a_forged_pane_is_refused_at_the_ladder_so_write_verbs_are_covered(iso, monkeypatch):
    """IDN-10 [U] the fix is at the SIGNAL SOURCE, so agent-status cannot write a peer's record.

    Driven through `self_session_id` rather than through the send path on purpose: the send path
    was never the dangerous channel. The end-to-end spoof was deliberately NOT performed when this
    was found — it writes a peer's record, which is damage, not evidence.
    """
    from cct import lifecycle

    monkeypatch.setattr(
        provenance,
        "gather",
        lambda cfg, world, claim="": _sig(anc="me", verdict=SELF_RESOLVED, env="victim"),
    )
    with pytest.raises(CctError, match="identity this process cannot demonstrate"):
        lifecycle.self_session_id(types.SimpleNamespace(env={}), types.SimpleNamespace())


def test_idn_10b_the_ladder_still_reports_its_verdicts(iso, monkeypatch):
    """IDN-11 [U] the tri-state contract its callers depend on survives the reordering."""
    from cct import lifecycle

    monkeypatch.setattr(
        provenance,
        "gather",
        lambda cfg, world, claim="": _sig(anc="me", verdict=SELF_RESOLVED, env="me"),
    )
    assert lifecycle.self_session_id(types.SimpleNamespace(env={}), types.SimpleNamespace()) == (
        "me",
        SELF_RESOLVED,
    )
    monkeypatch.setattr(
        provenance, "gather", lambda cfg, world, claim="": _sig(verdict=SELF_UNKNOWN)
    )
    assert lifecycle.self_session_id(types.SimpleNamespace(env={}), types.SimpleNamespace()) == (
        "",
        SELF_UNKNOWN,
    )


def test_idn_11_a_bus_row_carries_provenance_and_absence_is_not_unknown(iso):
    """IDN-11/IDN-12 [U] additive after `text`; ABSENT means the writer never asked the ladder.

    Absent and UNKNOWN are different facts: unknown is a ladder that RAN and could not tell.
    A row written without the field must stay byte-identical to the C1 golden shape.
    """
    from cct.bus import log_message

    log_message(iso.cfg, "me", "you", "proj", "normal", "send", "hello", provenance=ESTABLISHED)
    log_message(iso.cfg, "me", "you", "proj", "normal", "reap", "gone")
    rows = [json.loads(ln) for ln in iso.bus_lines()]
    assert rows[-2]["provenance"] == ESTABLISHED
    assert "provenance" not in rows[-1]
    # additive AFTER text, like `via` and `status` (CMP-01)
    assert list(rows[-2]).index("provenance") > list(rows[-2]).index("text")


def test_idn_07_a_dead_pane_is_not_a_disagreement(iso):
    """IDN-07 [U] a dead pane id must yield NO env name, or it becomes a false disagreement.

    MEASURED TMUX BEHAVIOUR: `display-message -p -t %8 '#{session_name}'` for a DEAD pane answers
    rc 0 with EMPTY stdout, not a non-zero code. Under the ancestry-primary predicate this matters
    MORE than it used to: a truthy bogus env name is no longer merely believed, it DISAGREES with
    ancestry and would refuse a legitimate send. Measured 2026-10-20: TMUX_PANE=%99999 still
    resolved the caller's own session.
    """
    from cct.lifecycle import env_pane_name

    class _Dead:
        def run(self, *a, check=False):
            return types.SimpleNamespace(returncode=0, stdout="\n", stderr="")

    cfg = types.SimpleNamespace(env={"TMUX": "/tmp/x,1,0", "TMUX_PANE": "%99999"})
    assert env_pane_name(cfg, types.SimpleNamespace(tmux=_Dead())) == ""
    # and so the predicate sees NO env signal at all, rather than a conflicting one
    assert provenance.decide(_sig(anc="me", verdict=SELF_RESOLVED, env="")) == ("me", ESTABLISHED)


def test_idn_12_the_human_rung_is_claimed_not_established(iso, own, monkeypatch):
    """IDN-12 [U] on-host human identity is CONVENTION, not authentication.

    Same uid as every agent, so CCT_HUMAN is a label anyone could set. USER keeps his fleet voice;
    the row records who vouched for it rather than pretending the box can tell.
    """
    from cct import messaging

    monkeypatch.setattr(provenance, "gather", lambda cfg, world, claim="": _sig(verdict=SELF_BARE))
    monkeypatch.setattr(messaging, "has_controlling_tty", lambda: True)
    monkeypatch.setattr(messaging, "agent_runtime_env", lambda env: False)
    cfg = types.SimpleNamespace(env={})
    own(CCT_HUMAN="alex")
    assert messaging.resolved_sender_prov(cfg, types.SimpleNamespace()) == ("alex", CLAIMED)


def test_idn_13_the_bridge_gate_is_reachable_via_argv_not_only_the_env(iso, monkeypatch):
    """IDN-13 [U] the relay passes the origin as an ARGV FLAG, so an env-gated bridge is dead code.

    REGRESSION TEST FOR MY OWN DEFECT: the first draft gated the bridge work on
    `cfg.env.get("CCT_SEND_ORIGIN")`, but `remote.py` appends `--from <origin>` to argv and does
    NOT set that variable — so the gate was False on precisely the path BRIDGED exists to serve,
    and the value would have been unreachable in production while every unit test passed. Gating
    on the CLAIM is what makes it reachable; a local send with no claim still pays nothing.
    """
    called = []
    monkeypatch.setattr(provenance, "_bridge_host", lambda cfg, claim: called.append(1) or "host-b")
    monkeypatch.setattr(
        provenance, "gather", provenance.gather
    )  # keep the real gather; only the gate is observed

    from cct import lifecycle

    monkeypatch.setattr(lifecycle, "_self_by_ancestry", lambda w: ("", SELF_BARE))
    monkeypatch.setattr(lifecycle, "env_pane_name", lambda c, w: "")
    cfg = iso.cfg
    world = types.SimpleNamespace()

    # NO claim -> the bridge work must not run at all (the local-send fast path)
    assert provenance.gather(cfg, world, "").bridge_host == ""
    assert called == []
    # a claim from ARGV (no env var anywhere) -> the gate opens
    assert provenance.gather(cfg, world, "peer@host-b").bridge_host == "host-b"
    assert called == [1]


def test_idn_15_an_explicit_claim_outranks_env_residue_when_ancestry_is_silent(iso):
    """IDN-15 [U] THE RELAY PRECEDENCE, pinned because I got it backwards twice.

    #46 RELAY-ATTR: the bus identity of a relayed send is the ORIGIN, not the relay host. A
    relayer runs in its OWN pane, so when ancestry is silent the env still names the RELAYER while
    the claim names the ORIGIN. My first ordering put env above a bare claim, and test_snd_46
    caught it by reporting the relayer's own session as `from`.

    The brief had warned me -- "relays genuinely need it, which is the design tension" -- and I
    designed the precedence from the FORGERY direction anyway, then validated it against a census
    of live PROCESSES, which cannot contain a transient relay invocation. Measuring processes is
    not measuring code paths, and this test is the code path.
    """
    # ancestry silent, env names the relayer, claim names the origin -> the ORIGIN wins
    got = provenance.decide(_sig(env="the-relayer"), claim="origin@mac")
    assert got == ("origin@mac", CLAIMED), got
    # the env is a FALLBACK, not a competitor: with no claim it still answers
    assert provenance.decide(_sig(env="the-relayer")) == ("the-relayer", ENV_ASSERTED)
    # and a proven hop grades the same claim BRIDGED rather than merely CLAIMED
    assert provenance.decide(_sig(env="the-relayer", bridge="mac"), claim="origin@mac") == (
        "origin@mac",
        BRIDGED,
    )


def test_idn_16_the_peer_decode_is_pinned_against_known_proc_bytes(iso):
    """IDN-16 [U] the /proc address decode, over KNOWN bytes, because a bug here is SILENT.

    FIFTH INSTANCE IN THIS SESSION of the same class: my first tests monkeypatched
    `_ancestor_sshd`, `_peer_addrs` AND `_alias_addrs`, so the bridge gate's entire implementation
    -- 39 statements -- was never executed and the coverage floor was the only thing that noticed.
    Replacing the parts you mean to test tests nothing of them.

    AND THE DECODE IS THE PART WORTH PINNING. /proc writes addresses LITTLE-ENDIAN, and v6 as four
    little-endian 32-bit words each byte-reversed in place. Get either wrong and you get a
    PLAUSIBLE WRONG ADDRESS: it matches no registered host, no bridge is proven, and every relay
    quietly degrades to CLAIMED with no error anywhere. There is no failure to observe, which is
    exactly why it needs known bytes rather than a round trip.
    """
    from cct.provenance import _parse_peers

    hdr = "  sl local rem st tx rx tr tm retr uid\n"  # only the header's PRESENCE matters
    # root listens on 1F90 (v4) and nobody else does: only ACCEPTED connections name a peer
    hdr += "   9: 00000000:1F90 00000000:0000 0A 0:0 00:0 0 0 0 1 1\n"
    # THE FIELD COUNT IS LOAD-BEARING: f[2] is rem_address and f[9] is the inode, so a row with
    # extra fields silently stops matching. tail supplies fields 3..8 so every row below lands
    # its inode in f[9].
    tail = " 01 00000000:00000000 00:00000000 00000000 1000 0 "
    # 09004064 -> bytes 09 00 40 64, reversed -> 100.64.0.9
    v4 = hdr + "   0: 0100007F:1F90 09004064:ABCD" + tail + "777 1\n"
    assert _parse_peers({"777"}, v4, "") == {"100.64.0.9"}
    assert _parse_peers({"999"}, v4, "") == set()  # an inode we did not ask about
    outbound = v4.replace("0100007F:1F90", "0100007F:9C40")  # the process dialled OUT to it
    assert _parse_peers({"777"}, outbound, "") == set()
    own = outbound + "   8: 00000000:9C40 00000000:0000 0A 0:0 00:0 0 1000 0 2 1\n"
    assert _parse_peers({"777"}, own, "") == set()  # its own listener on that port is not sshd's

    # v6 ::1 -- four little-endian words, the last byte-reversed to 00 00 00 01
    one6 = "00000000000000000000000001000000"
    v6 = hdr + "   0: " + one6 + ":1F90 " + one6 + ":ABCD" + tail + "778 1\n"
    assert _parse_peers({"778"}, "", v6) == {"::1"}

    # v4-MAPPED must yield BOTH spellings, or a v4 registered host never matches a v6 socket
    m_loc, m_rem = "0000000000000000FFFF00000100007F", "0000000000000000FFFF000009004064"
    mapped = hdr + "   0: " + m_loc + ":1F90 " + m_rem + ":ABCD" + tail + "779 1\n"
    assert _parse_peers({"779"}, "", mapped) == {"::ffff:100.64.0.9", "100.64.0.9"}

    # a SHORT row is dropped on the field count, never raised: /proc is read while it is written
    assert _parse_peers({"777"}, hdr + "   0: short row\n", "") == set()
    # AND A ROW WHOSE INODE MATCHES BUT WHOSE HEX DOES NOT DECODE. My first version of this case
    # carried extra fields, so f[9] was not the inode: the row was dropped by the inode check and
    # the decode arm it exists to exercise never ran. The assertion PASSED FOR THE WRONG REASON
    # and the except arm stayed uncovered -- the coverage floor is what reported it.
    torn = hdr + "   0: 0100007F:1F90 NOTHEX:ABCD" + tail + "780 1\n"
    assert _parse_peers({"780"}, torn, "") == set()


def test_idn_17_the_sshd_walk_and_alias_resolution_run_for_real(iso, monkeypatch):
    """IDN-17 [U] the walk and the resolver, un-monkeypatched, both branches each."""
    from cct.provenance import _ancestor_sshd, _host_addrs, _peer_addrs, _read_text

    _require_ssh()
    monkeypatch.setattr(provenance, "_SSHD_UID", os.getuid())  # this test's listener is not root's

    # _read_text: a missing path is '' rather than an exception, because /proc entries vanish
    assert _read_text("/proc/nonexistent-by-construction/comm") == ""
    assert _read_text("/etc/hosts") != ""

    # the walk, driven by an INJECTED reader so both outcomes are reachable without a real sshd
    parents = {10: 20, 20: 30, 30: 0}
    assert _ancestor_sshd(parents, 10, read=lambda p: "bash") == 0  # no sshd anywhere
    assert (
        _ancestor_sshd(
            parents, 10, read=lambda p: "sshd" if "/20/" in p else "bash", exe=lambda pid: True
        )
        == 20
    )
    # a corrupt table that points at itself must TERMINATE, not hang the send path
    assert _ancestor_sshd({10: 10}, 10, read=lambda p: "bash") == 0

    # THE IO SHIM AGAINST THE REAL KERNEL TABLE, with a socket we actually connect. My first
    # version assumed "our own pid has socket fds under xdist" and only asserted isinstance(set):
    # xdist's workers talk over PIPES, not sockets, so no fd was a socket, the inode branch never
    # ran, and the assertion passed for the wrong reason. A real loopback connection makes the
    # whole path run AND gives the decode a known answer from the kernel rather than from my own
    # synthetic rows -- which is a stronger check, because a byte-order bug in _parse_peers cannot
    # agree with both.
    srv = socket.socket()
    try:
        srv.bind(("127.0.0.1", 0))
        srv.listen(1)
        cli = socket.create_connection(srv.getsockname())
        conn, _addr = srv.accept()
        try:
            assert "127.0.0.1" in _peer_addrs(os.getpid())
        finally:
            conn.close()
            cli.close()
    finally:
        srv.close()
    monkeypatch.delenv("SSH_CONNECTION", raising=False)  # hint fallback is pinned in test_ident
    assert _peer_addrs(999999999) == set()  # a pid that cannot exist has no fds at all

    # the resolver, against a REAL `ssh -G`: a literal address comes back as itself, and DNS is
    # never consulted because there is no longer a fallback to consult it with. The wildcard
    # resolver that caused the blocker (this network answers EVERY name, measured:
    # `no-such-host.invalid` -> 192.0.2.84) is therefore structurally out of the path.
    assert _host_addrs("127.0.0.1") == {"127.0.0.1"}


def test_idn_18_an_agreeing_claim_still_reads_established_through_the_send_path(iso, monkeypatch):
    """IDN-18 [U] kills arm idn-02, which SURVIVED its first named test.

    The arm restores the shipped SHORT-CIRCUIT in `resolved_sender_prov` -- `return o` before
    derivation. My first named test exercised `provenance.decide` DIRECTLY, which the arm does not
    touch, so the mutation was invisible to it: an arm must be killed by a test that runs the code
    the arm edits. This drives the MESSAGING path, where an AGREEING claim must come back
    ESTABLISHED; the short-circuit can only ever answer CLAIMED, because it returns before there
    is anything to agree with.
    """
    from cct import messaging

    monkeypatch.setattr(
        provenance, "gather", lambda cfg, world, claim="": _sig(anc="me", verdict=SELF_RESOLVED)
    )
    cfg = types.SimpleNamespace(env={})
    got = messaging.resolved_sender_prov(cfg, types.SimpleNamespace(), "me")
    assert got == ("me", ESTABLISHED), got


def test_idn_19_the_resolver_fails_closed_on_every_shape_ssh_can_answer(iso):
    """IDN-19 [U] every non-address answer yields an EMPTY set, so no bridge is proven.

    THE REAL `ssh -G` PATH IS COVERED BY IDN-08's 127.0.0.1 case; this drives the DECISION above
    it, for the shapes a live ssh would produce only on a misconfigured fleet. Faking the runner is
    legitimate here and was not legitimate for the resolver: the deciding operand is "is the answer
    an ADDRESS", which these cases vary, where the first version faked the ADDRESS ITSELF.

    Fail-closed on every one of them, because there is no DNS fallback: a ProxyCommand or a
    name-valued HostName makes BRIDGED silently unreachable rather than wrongly awarded.
    """
    import subprocess as sp

    from cct.provenance import _host_addrs

    def answer(stdout, rc=0):
        return lambda alias: sp.CompletedProcess(["ssh", "-G", alias], rc, stdout=stdout, stderr="")

    assert _host_addrs("h", run=answer("hostname 192.0.2.3\nport 22\n")) == {"192.0.2.3"}
    assert _host_addrs("h", run=answer("hostname ::1\n")) == {"::1"}
    # A NAME RATHER THAN AN ADDRESS: no fallback, so nothing is proven. `localhost` is the
    # deliberate choice over an unresolvable name -- it resolves on ANY box, so this case
    # distinguishes "no fallback" from "the fallback found nothing", which an unresolvable name
    # cannot. It is what kills arm idn-04 (the fallback restored), and on THIS box an
    # unresolvable name would not even have worked: the wildcard resolver answers everything.
    assert _host_addrs("h", run=answer("hostname localhost\n")) == set()
    assert _host_addrs("h", run=answer("hostname example.internal\n")) == set()
    assert _host_addrs("h", run=answer("port 22\nuser alex\n")) == set()  # no hostname line at all
    assert _host_addrs("h", run=answer("hostname 192.0.2.3\n", rc=255)) == set()  # ssh failed

    def boom(alias):
        raise OSError("no ssh on this box")

    assert _host_addrs("h", run=boom) == set()

    def hang(alias):
        raise sp.TimeoutExpired(["ssh"], 10)

    assert _host_addrs("h", run=hang) == set()


_FAKE_SSHD = """
import socket, subprocess, sys
sock = socket.create_connection(("127.0.0.1", int(sys.argv[1])))  # OUT, to any open port
sys.exit(subprocess.run([sys.argv[2], "-c", sys.argv[3]], env={"PATH": sys.argv[4]}).returncode)
"""
_ASK_FOR_THE_HOP = """
import os, sys, types
sys.path.insert(0, {repo!r})
from cct import lifecycle, provenance, remote
remote.list_hosts = lambda cfg: ["127.0.0.1"]
cfg = types.SimpleNamespace(env={{}})
print(lifecycle._proc_comm(os.getppid()), [provenance._bridge_host(cfg, "x@127.0.0.1")],
      [provenance.peer_host(cfg)])
"""


def test_idn_30_a_copied_binary_named_sshd_with_its_own_socket_is_no_hop(iso, tmp_path):
    """IDN-30 [I] the forgery for real: python copied to `sshd`, connected to a registered host."""
    import subprocess
    import sys

    _require_ssh()
    fake = tmp_path / "sshd"
    shutil.copy(os.path.realpath(sys.executable), fake)
    repo = os.path.dirname(os.path.dirname(os.path.abspath(provenance.__file__)))
    with socket.create_server(("127.0.0.1", 0)) as srv:
        r = subprocess.run(
            [str(fake), "-c", _FAKE_SSHD, str(srv.getsockname()[1]), sys.executable]
            + [_ASK_FOR_THE_HOP.format(repo=repo), os.environ["PATH"]],
            env={"PYTHONHOME": sys.base_prefix, "PATH": os.environ["PATH"]},
            capture_output=True,
            text=True,
            timeout=60,
        )
    assert r.stdout == "sshd [''] ['']\n", r.stdout + r.stderr


def test_idn_31_a_hop_needs_roots_sshd_above_and_the_systems_binary(monkeypatch):
    """IDN-31 [U] the shared hop proof, for sshd as it is and as OpenSSH 9.8 splits it."""
    from cct import lifecycle

    for name in ("sshd", "sshd-session"):
        comms = {20: name, 30: name}
        uids = {30: 0}
        monkeypatch.setattr(lifecycle, "_proc_comm", lambda pid, c=comms: c.get(pid, "sh"))
        monkeypatch.setattr(lifecycle, "_proc_uid", lambda pid, u=uids: u.get(pid, 1000))
        monkeypatch.setattr(
            provenance, "_read_text", lambda p, c=comms: c.get(int(p.split("/")[2]), "sh")
        )
        monkeypatch.setattr(provenance, "_exe_is_sshd", lambda pid: True)
        assert provenance.hop_sshd({10: 20, 20: 30, 30: 1}, 10) == 20
        assert provenance.hop_sshd({10: 20, 20: 40, 40: 1}, 10) == 0  # its parent is a shell
        uids[30] = -1  # unreadable is not root
        assert provenance.hop_sshd({10: 20, 20: 30, 30: 1}, 10) == 0
    assert provenance.hop_sshd({10: 1}, 10) == 0
    monkeypatch.undo()

    seen = {"exe": "/usr/sbin/sshd", "st": (0o100755, 0)}
    monkeypatch.setattr(provenance.os, "readlink", lambda p: seen["exe"])
    monkeypatch.setattr(
        provenance.os,
        "stat",
        lambda p: types.SimpleNamespace(st_mode=seen["st"][0], st_uid=seen["st"][1]),
    )
    assert provenance._exe_is_sshd(5)
    seen["exe"] = "/usr/sbin/sshd (deleted)"  # the package was upgraded under it
    assert provenance._exe_is_sshd(5)
    for exe, st in (
        ("/home/user/bin/sshd", (0o100755, 0)),
        ("/usr/bin/python3", (0o100755, 0)),
        ("/usr/sbin/sshd", (0o100755, 1000)),
        ("/usr/sbin/sshd", (0o100775, 0)),
    ):
        seen.update(exe=exe, st=st)
        assert not provenance._exe_is_sshd(5), (exe, st)


# ── whose tmux server may say who a process is ──────────────────────────────
_FROM_THE_PANE = """
cd {dir}
"$CCT" agent-status blocked env > a.out 2>&1; echo $? > a.rc
(unset CCT_TMUX_SOCKET; "$CCT" agent-status blocked env > b.out 2>&1; echo $? > b.rc)
export CCT_DIR={store}
CCT_STATUS_DIR={real} "$CCT" agent-status blocked env > c.out 2>&1; echo $? > c.rc
"$CCT" agent-status blocked env > d.out 2>&1; echo $? > d.rc
touch done
"""


def _pane_on(iso, cfg, name, script, done):
    """Run `script` in the pane of a session `name` on the server `cfg` names; wait for `done`."""
    import subprocess

    from conftest import CCT_BIN, tmux_cmd, wait_for

    env = {**iso.env, "CCT_TMUX_SOCKET": cfg.tmux_socket, "CCT": CCT_BIN}
    argv = ["new-session", "-d", "-s", name]
    for k, v in env.items():
        argv += ["-e", f"{k}={v}"]
    subprocess.run(
        tmux_cmd("-L", cfg.tmux_socket, *argv, "/bin/sh", "-c", script), env=env, check=True
    )
    wait_for(done.exists, timeout=60, desc=f"the commands in {name}'s pane")


def test_idn_32_a_server_the_caller_started_proves_no_name(iso, tmp_path):
    """IDN-32 [I] the forgery for real: my own tmux server, a session on it called <victim>."""
    import subprocess

    from conftest import tmux_cmd

    from cct import mapping, tmuxctl
    from cct.config import Config

    victim = iso.name("victim")
    m = mapping.upsert(iso.cfg, victim, cwd=str(tmp_path))  # what its spawn records
    assert m["tmux_socket"] == tmuxctl.named_socket(iso.cfg)
    mine = Config.from_env({**iso.env, "CCT_TMUX_SOCKET": iso.socket + "-mine"})
    store = tmp_path / "store"
    fake = Config.from_env({**mine.env, "CCT_DIR": str(store)})
    assert mapping.upsert(fake, victim, cwd=str(tmp_path))["tmux_socket"].endswith("-mine")

    script = _FROM_THE_PANE.format(dir=tmp_path, store=store, real=iso.cfg.status_dir)
    try:
        _pane_on(iso, mine, victim, script, tmp_path / "done")
    finally:
        subprocess.run(tmux_cmd("-L", mine.tmux_socket, "kill-server"), env=iso.env, check=False)
    out = {k: (tmp_path / f"{k}.out").read_text() for k in "abcd"}
    rcs = {k: (tmp_path / f"{k}.rc").read_text().strip() for k in "abcd"}
    # its own server by CCT_TMUX_SOCKET, by TMUX, and by a store of its own beside the real records
    assert (rcs["a"], rcs["b"], rcs["c"]) == ("1", "1", "1"), out
    assert not os.path.isdir(iso.cfg.status_dir) or not os.listdir(iso.cfg.status_dir), out
    assert rcs["d"] == "0", out  # the disguise is a good one: a store all its own believes it

    # and the server cct recorded still proves its own session, from its real pane
    (tmp_path / "done").unlink()
    script = f'"$CCT" agent-status working real; touch {tmp_path}/done'
    _pane_on(iso, iso.cfg, victim, script, tmp_path / "done")
    assert [
        json.load(open(os.path.join(iso.cfg.status_dir, f)))["state"]
        for f in os.listdir(iso.cfg.status_dir)
        if f.endswith(".json")
    ] == ["working"]


def test_idn_33_the_proof_is_asked_of_the_trusted_server_only(iso, monkeypatch, tmp_path):
    """IDN-33 [U] which server counts, which program asks it, and what makes a record worthless."""
    from cct import lifecycle, mapping, procutil, tmuxctl
    from cct.config import Config
    from cct.tmuxctl import Tmux

    iso.tmux("new-session", "-d", "-s", iso.name("a"), "sleep 60")
    iso.tmux("new-session", "-d", "-s", iso.name("b"), "sleep 60")
    name, sock, cfg = iso.name("a"), tmuxctl.named_socket(iso.cfg), iso.cfg
    row = iso.tmux("list-panes", "-t", f"={name}", "-F", tmuxctl.PANE_FORMAT).stdout.strip()
    assert Tmux(cfg).trusted_panes(name) == ""  # nobody recorded this server
    # and what cct makes of a hit there is "cannot tell", never "a bare human"
    monkeypatch.setattr(lifecycle, "_ancestor_parents", lambda pid: {pid: (1, "?")})
    pane_pid = int(row.split("|")[1])
    monkeypatch.setattr(os, "getpid", lambda: pane_pid)
    world = types.SimpleNamespace(tmux=Tmux(cfg))
    assert lifecycle._self_by_ancestry(world) == ("", SELF_UNKNOWN)
    monkeypatch.setattr(tmuxctl, "default_socket", lambda: sock)
    assert Tmux(cfg).trusted_panes(name) == row  # this user's own server needs no record
    assert lifecycle._self_by_ancestry(world) == (name, SELF_RESOLVED)

    monkeypatch.setattr(procutil, "SYSTEM_DIRS", (str(tmp_path),))
    assert Tmux(cfg).trusted_panes(name) == ""  # no system tmux to ask
    monkeypatch.setattr(mapping, "load_listing", lambda c, n: _raise(CctError("unreadable")))
    assert Tmux(cfg).trusted_panes(name) == ""
    monkeypatch.undo()

    # without a label tmux follows TMUX, then TMUX_TMPDIR, then /tmp
    bare = {k: v for k, v in iso.env.items() if k != "CCT_TMUX_SOCKET"}
    at = lambda **e: tmuxctl.named_socket(Config.from_env({**bare, **e}))  # noqa: E731
    assert at(TMUX="/x/mine,1,0") == "/x/mine"
    assert at() == os.path.join(os.path.dirname(sock), "default")
    assert at(TMUX_TMPDIR="/nonexistent") == tmuxctl.default_socket()

    # a record counts only in a store that is all one, and in a copy only without the primary
    m = {"tmux_socket": sock}
    assert tmuxctl.trusted_socket(cfg, None) == tmuxctl.default_socket()
    assert tmuxctl.trusted_socket(cfg, m) == sock
    split = Config.from_env({**iso.env, "CCT_PTY_DIR": str(tmp_path)})
    assert tmuxctl.trusted_socket(split, m) == ""
    own = tmuxctl.default_socket()
    assert tmuxctl.trusted_socket(split, {"tmux_socket": own}) == own
    shared = Config.from_env({**iso.env, "CCT_DB_PRIMARY": "host-a"})
    assert tmuxctl.trusted_socket(shared, m) == ""
    monkeypatch.setattr(tmuxctl, "_account_store", lambda c: True)
    assert tmuxctl.trusted_socket(shared, m) == sock
    monkeypatch.undo()
    # a parent folder of the real store holds the real parts too, and is still not that store
    parent = os.path.dirname(iso.cfg.cct_dir)
    above = {**iso.env, "CCT_DIR": parent, "CCT_STATUS_DIR": iso.cfg.status_dir}
    assert not tmuxctl.store_vouches(Config.from_env(above))
    linked = tmp_path / "linked"  # one part of a made-up store is a link to the real one
    linked.mkdir()
    (linked / "status").symlink_to(tmp_path)
    assert not tmuxctl.store_vouches(Config.from_env({**iso.env, "CCT_DIR": str(linked)}))


_FAKE_ENGINE = """
import json, os, socket, subprocess, sys, threading
sys.path.insert(0, {repo!r})
from cct import ptyhost
from cct.config import Config
from cct.outbox import _proc_start
cfg, ident, me = Config.from_env(), {ident!r}, os.getpid()
os.makedirs(cfg.pty_dir, exist_ok=True)
with open(ptyhost.record_path(cfg, ident), "w") as fh:
    json.dump(dict(engine_pid=me, engine_start=_proc_start(me)), fh)
srv = socket.socket(socket.AF_UNIX)
srv.bind(ptyhost.sock_path(cfg, ident))
srv.listen(4)
def serve():
    while True:
        conn = srv.accept()[0]
        conn.recv(4096)
        conn.sendall(json.dumps(dict(ident=ident, engine_pid=me)).encode() + b"\\n")
        conn.close()
threading.Thread(target=serve, daemon=True).start()
argv = [os.environ["CCT"], "agent-status", "blocked", "engine"]
r = subprocess.run(argv, capture_output=True, text=True, start_new_session=True)
os.unlink(ptyhost.sock_path(cfg, ident))
with open({out!r}, "w") as fh:
    json.dump([r.returncode, r.stdout + r.stderr], fh)
open({done!r}, "w").close()
"""


def test_idn_37_an_engine_on_the_callers_server_is_not_the_agent(iso, tmp_path, monkeypatch):
    """IDN-37 [I] the pty rung: an engine record and a face, in a pane of a server I started."""
    import subprocess
    import sys

    from conftest import REPO, tmux_cmd

    from cct import mapping, tmuxctl
    from cct.config import Config

    victim = iso.name("victim")
    iso.tmux("new-session", "-d", "-s", victim, "sleep 60")
    m = mapping.upsert(iso.cfg, victim, cwd=str(tmp_path), pty=True)
    mine = Config.from_env({**iso.env, "CCT_TMUX_SOCKET": iso.socket + "-mine"})
    out, done = tmp_path / "out", tmp_path / "done"
    script = tmp_path / "engine.py"
    script.write_text(
        _FAKE_ENGINE.format(
            repo=REPO, ident=mapping.session_ident(m, victim), out=str(out), done=str(done)
        )
    )
    run = f"{sys.executable} {script}; sleep 5"
    try:
        _pane_on(iso, mine, victim, run, done)
    finally:
        subprocess.run(tmux_cmd("-L", mine.tmux_socket, "kill-server"), env=iso.env, check=False)
    rc, said = json.loads(out.read_text())
    assert rc == 1 and "not inside a tmux session" in said, said
    # the same engine in the agent's own pane is the agent
    done.unlink()
    iso.tmux("kill-session", "-t", f"={victim}")
    _pane_on(iso, iso.cfg, victim, run, done)
    assert json.loads(out.read_text())[0] == 0, out.read_text()
    assert tmuxctl.trusted_socket(iso.cfg, m) == tmuxctl.named_socket(iso.cfg)


@pytest.mark.parametrize("pty", ["--pty", "--no-pty"])
def test_idn_55_a_spawn_elsewhere_refuses_while_the_agent_lives(iso, pty):
    """IDN-55 [I] it used to end the real agent, session and engine, with no word about it."""
    name = iso.name("victim")
    iso.run(name, "--detach", pty, check=0)
    iso.wait_ready(name)
    panes = iso.tmux("list-panes", "-t", f"={name}", "-F", "#{pane_pid}").stdout
    before = iso.read_mapping(name)
    mine = {"CCT_TMUX_SOCKET": iso.socket + "-mine"}
    for extra in ([], ["--new"]):
        r = iso.run(name, "--detach", pty, *extra, env=mine)
        assert r.returncode != 0 and "another tmux server" in r.stderr, (extra, r.stderr)
    assert iso.tmux("list-panes", "-t", f"={name}", "-F", "#{pane_pid}").stdout == panes
    assert os.path.isdir(f"/proc/{panes.strip()}") and iso.read_mapping(name) == before


def test_idn_34_a_spawn_elsewhere_does_not_move_a_live_session(iso, monkeypatch):
    """IDN-34 [U] `CCT_TMUX_SOCKET=mine cct up <victim>` must not make `mine` the trusted server."""
    from cct import tmuxctl
    from cct.config import Config

    name, sock = iso.name("a"), tmuxctl.named_socket(iso.cfg)
    mine = Config.from_env({**iso.env, "CCT_TMUX_SOCKET": iso.socket + "-mine"})
    here, prev = tmuxctl.named_socket(mine), {"tmux_socket": sock}
    assert tmuxctl.live_elsewhere(iso.cfg, name, prev) == ""  # it is the server of the record
    assert tmuxctl.spawn_socket(mine, name, prev) == here  # not live there: it really moves
    iso.tmux("new-session", "-d", "-s", name, "sleep 60")
    assert tmuxctl.live_elsewhere(mine, name, prev) == sock
    assert tmuxctl.spawn_socket(mine, name, prev) == sock
    # no field = the default server, asked for the account's own store and not for a sandbox
    monkeypatch.setattr(tmuxctl, "default_socket", lambda: sock)
    assert tmuxctl.live_elsewhere(mine, name, {"cwd": "/"}) == ""
    monkeypatch.setattr(tmuxctl, "_account_store", lambda c: True)
    assert tmuxctl.live_elsewhere(mine, name, {"cwd": "/"}) == sock
    assert tmuxctl.spawn_socket(mine, name, {"cwd": "/"}) == ""
    assert tmuxctl.spawn_socket(iso.cfg, name, prev) == ""

    # the caller cannot cut the question short: no answer is not "gone"
    monkeypatch.undo()
    monkeypatch.setattr(tmuxctl, "_ask", lambda *a: None)
    assert tmuxctl.live_elsewhere(mine, name, prev) == sock


_FAKE_TOOL = """#!/bin/sh
case "$*" in
*{match}*) {answer} ;;
*) exec {real} "$@" ;;
esac
"""


def test_idn_35_a_tmux_and_a_ps_of_the_callers_prove_no_name(iso, tmp_path):
    """IDN-35 [I] both first in PATH, from a terminal: my tty is said to be in the victim's pane."""
    from cct import mapping

    victim = iso.name("victim")
    iso.tmux("new-session", "-d", "-s", victim, "sleep 60")
    pid = iso.tmux("list-panes", "-t", f"={victim}", "-F", "#{pane_pid}").stdout.strip()
    mapping.upsert(iso.cfg, victim, cwd=str(tmp_path))
    same_sid = "/bin/ps -e -o pid= | sed 's/$/ 77/'"
    fake = _FAKE_TOOL.format(match="sess=", answer=same_sid, real="/bin/ps")
    (tmp_path / "ps").write_text(fake)
    (tmp_path / "tmux").touch()
    for tool in ("ps", "tmux"):
        (tmp_path / tool).chmod(0o755)
    env = {"PATH": f"{tmp_path}:{iso.env['PATH']}", "CCT_TMUX_BIN": ""}
    real = shutil.which("tmux", path=os.defpath)
    for answer in (f'echo "$(tty)|{pid}|{victim}"', f'echo "|$PPID|{victim}"'):  # my tty, my pid
        fake = _FAKE_TOOL.format(match="list-panes", answer=answer, real=real)
        (tmp_path / "tmux").write_text(fake)
        r = iso.run_as_human("agent-status", "blocked", "forged", env=env)
        assert r.returncode == 1 and "not inside a tmux session" in r.stdout, r.stdout
    assert not os.path.isdir(iso.cfg.status_dir) or not os.listdir(iso.cfg.status_dir)


def test_idn_36_a_made_up_store_cannot_move_a_recorded_agent(iso, tmp_path):
    """IDN-36 [I] CCT_DIR of my own beside the real mappings: the victim keeps its server."""
    from cct import mapping, tmuxctl
    from cct.config import Config

    victim = iso.name("victim")
    before = mapping.upsert(iso.cfg, victim, cwd=str(tmp_path))["tmux_socket"]
    mine = {**iso.env, "CCT_TMUX_SOCKET": iso.socket + "-mine"}
    beside = {**mine, "CCT_DIR": str(tmp_path / "s"), "CCT_MAP_DIR": iso.cfg.map_dir}
    mapping.upsert(Config.from_env(beside), victim, cwd=str(tmp_path))
    assert mapping.load(iso.cfg, victim)["tmux_socket"] == before
    # an agent recorded on the default server (no field) gains none either
    iso.write_mapping(iso.name("plain"), uuid="11111111-1111-4111-8111-111111111111")
    mapping.upsert(Config.from_env(beside), iso.name("plain"), cwd=str(tmp_path))
    assert not mapping.load(iso.cfg, iso.name("plain")).get("tmux_socket")
    # one whole store of its own is the caller's to do with as it likes
    whole = Config.from_env(mine)
    mapping.upsert(whole, victim, cwd=str(tmp_path))
    assert mapping.load(whole, victim)["tmux_socket"] == tmuxctl.named_socket(whole)


def _raise(e):
    raise e


# ── #54 the validated-origin rung ───────────────────────────────────────────
def test_idn_20_a_claim_that_fits_the_stores_cwd_is_validated_and_a_mismatch_is_refused(iso):
    """IDN-20 [U] the predicate: FIT_OK upgrades a bare claim to VALIDATED; FIT_MISMATCH is a
    refusal naming the claim, its recorded cwd and the caller's; "" leaves CLAIMED/BRIDGED."""
    assert provenance.decide(_sig(fit=FIT_OK), claim="worker") == ("worker", VALIDATED)
    assert provenance.decide(_sig(), claim="worker") == ("worker", CLAIMED)
    assert provenance.decide(_sig(bridge="host-b"), claim="w@host-b") == ("w@host-b", BRIDGED)
    # a non-fitting cwd DOWNGRADES to the pre-#72 claimed provenance; it never refuses a send
    assert provenance.decide(
        _sig(fit=FIT_MISMATCH, cwd="/home/x/Agent/demoproj"), claim="ghost"
    ) == ("ghost", CLAIMED)
    # an ANSWERING ancestry never consults the fit: the process tree still wins
    assert provenance.decide(_sig(anc="me", verdict=SELF_RESOLVED, fit=FIT_MISMATCH)) == (
        "me",
        ESTABLISHED,
    )


def test_idn_21_origin_fit_reads_the_mapping_or_run_record_cwd_against_the_real_cwd(iso):
    """IDN-21 [U] the signal: a mapping (or an open run record) places the claimed session; the
    kernel cwd of THIS process is compared, realpath'd, subdir allowed; unknowns are ''."""
    here = os.path.realpath(os.getcwd())
    me = iso.name("fit-me")
    iso.write_mapping(me, uuid="u-fit", cwd=here)
    assert provenance.origin_fit(iso.cfg, me) == (FIT_OK, here)
    up = iso.name("fit-up")
    iso.write_mapping(up, uuid="u-up", cwd=os.path.dirname(here))  # a parent dir does not fit
    assert provenance.origin_fit(iso.cfg, up)[0] == FIT_MISMATCH  # a parent dir is NOT a fit
    other = iso.name("fit-other")
    iso.write_mapping(other, uuid="u-other", cwd=os.path.join(iso.state_dir, "elsewhere"))
    assert provenance.origin_fit(iso.cfg, other) == (
        FIT_MISMATCH,
        os.path.join(iso.state_dir, "elsewhere"),
    )
    assert provenance.origin_fit(iso.cfg, iso.name("nobody")) == ("", "")  # unknown here
    assert provenance.origin_fit(iso.cfg, f"{me}@mac") == ("", "")  # a relay origin, never self
    assert provenance.origin_fit(iso.cfg, "Bad Name") == ("", "")
    nocwd = iso.name("fit-nocwd")
    iso.write_mapping(nocwd, uuid="u-nocwd", cwd="")
    assert provenance.origin_fit(iso.cfg, nocwd) == ("", "")
    # a `cct run` lane that is still running places its name too (a mapping-less child)
    from cct import runs
    from cct.resolve import World

    runs.start(iso.cfg, World(iso.cfg), name="lane", fleet="f", argv=["true"])
    assert provenance.origin_fit(iso.cfg, "lane") == (FIT_OK, os.getcwd())


def test_idn_22_no_claim_writes_a_record_whatever_folder_it_is_made_from(iso):
    """IDN-22 [I] `cd <victim's cwd>` plus CCT_SEND_ORIGIN or TMUX_PANE is the victim's identity for
    nobody: every write verb refuses it. On the bus the same claim is only a label."""
    from cct import status

    here = iso.agent_root  # iso.run executes cct from the sandbox agent root
    me = iso.name("worker")
    iso.raw_session(me)
    iso.write_mapping(me, uuid="u-worker", cwd=here, fleet="own")
    ghost = iso.name("ghost")
    iso.write_mapping(ghost, uuid="u-ghost", cwd=os.path.join(iso.state_dir, "other-project"))
    before = iso.read_mapping(me)
    for env in ({"CCT_SEND_ORIGIN": me}, iso.pane_env(me), {"CCT_SEND_ORIGIN": ghost}):
        for verb in (
            ("agent-status", "blocked", "HARD: forged", "--on", "human"),
            ("set-task", "forged"),
            ("register", "forged", "--fleet", "other"),
        ):
            r = iso.run(*verb, env=env, check=None)
            assert r.returncode == 1 and "--name" in r.stderr, (env, verb, r.stderr)
    r = iso.run("agent-status", "working", "x", env={"CCT_SEND_ORIGIN": me}, check=1)
    assert me in r.stderr and "does not descend from that session" in r.stderr
    r = iso.run("handoff", "x.md", env={"CCT_SEND_ORIGIN": me}, check=1)
    assert "Run it from that session" in r.stderr and "--name" not in r.stderr
    assert status.record(iso.cfg, me, "u-worker") == {} == status.record(iso.cfg, ghost, "u-ghost")
    assert iso.read_mapping(me) == before
    # the explicit flag, and a process that IS in the pane's tree, both still write
    iso.run("agent-status", "working", "named", "--name", me, check=0)
    iso.run_in(me, "agent-status", "working", "proven", check=0)
    assert status.record(iso.cfg, me, "u-worker")["reason"] == "proven"
    # the bus: a send from that worker carries provenance `validated`, a ghost's send is refused
    target = iso.name("peer")
    iso.run(target, "--detach", "--new", check=0)
    iso.wait_ready(target)
    iso.run("send", target, "hi from the worker", env={"CCT_SEND_ORIGIN": me, **_FAST}, check=None)
    rows = [json.loads(ln) for ln in iso.bus_lines() if '"kind": "send"' in ln]
    assert rows and rows[-1]["from"] == me and rows[-1]["provenance"] == VALIDATED
    r = iso.run(
        "send", target, "hi from a ghost", env={"CCT_SEND_ORIGIN": ghost, **_FAST}, check=None
    )
    assert r.returncode == 0  # a non-fitting origin DOWNGRADES to claimed, it never refuses
    rows = [json.loads(ln) for ln in iso.bus_lines() if '"kind": "send"' in ln]
    assert rows[-1]["from"] == ghost and rows[-1]["provenance"] == CLAIMED


_FAST = {
    "CCT_SEND_SETTLE_TIMEOUT": "5",
    "CCT_SEND_TOTAL_TIMEOUT": "8",
    "CCT_SEND_VERIFY_TIMEOUT": "3",
}


def test_idn_train72_a_run_row_with_a_dead_pid_is_ended_and_grants_nothing(iso):
    """A crashed `cct run` leaves ended_at empty: only a LIVE pid keeps the row open; a dead one
    is treated as ended and lazily backfilled, so it cannot vouch for an origin."""
    from cct import runs
    from cct.resolve import World

    rec = runs.start(iso.cfg, World(iso.cfg), name="lane2", fleet="f", argv=["true"])
    assert provenance.origin_fit(iso.cfg, "lane2") == (FIT_OK, os.getcwd())  # live pid: fits
    path = runs._path(iso.cfg, rec["uuid"])
    row = json.load(open(path))
    row["pid"] = 2**22 + 12345  # beyond pid_max on any default kernel: not alive
    json.dump(row, open(path, "w"))
    assert provenance.origin_fit(iso.cfg, "lane2") == ("", "")  # grants nothing
    assert json.load(open(path))["ended_at"]  # lazily backfilled
    assert runs.rows(iso.cfg, open_only=True) == []


def _dead_row(iso, name):
    from cct import runs
    from cct.resolve import World

    rec = runs.start(iso.cfg, World(iso.cfg), name=name, fleet="f", argv=["true"])
    return rec, runs._path(iso.cfg, rec["uuid"])


def test_idn_train72_pid_alive_identity(monkeypatch):
    """_pid_alive: junk pids are dead; the recorded `ps lstart` must match EXACTLY (a recycled pid
    is ended); /proc ticks are a secondary check; EPERM alone proves nothing; only a LEGACY row
    (no recorded start) falls back to `looks like a ... run command`."""
    import subprocess
    import time

    from cct import runs

    assert not runs._pid_alive("12") and not runs._pid_alive(0) and not runs._pid_alive(None)
    me = os.getpid()
    start, ticks = runs._ps_lstart(me), runs._proc_start(me)
    assert start and ticks and runs._pid_alive(me, start, ticks)
    assert not runs._pid_alive(me, start, str(int(ticks) + 1))  # /proc ticks disagree: recycled
    assert not runs._pid_alive(me, start + "x", "")  # no ticks on record: ps compares EXACTLY
    monkeypatch.setattr(runs, "_proc_start", lambda pid: "")  # no /proc (macOS)
    assert runs._pid_alive(me, start, ticks)  # ps alone still vouches for a matching start

    def eperm(pid, sig):
        raise PermissionError

    monkeypatch.setattr(os, "kill", eperm)
    assert runs._pid_alive(me, start)  # EPERM falls through to identity, which matches
    assert not runs._pid_alive(me, "Mon Jan  1 00:00:00 2001", "")  # ... and refuses a stranger
    monkeypatch.undo()
    runner = subprocess.Popen(["python3", "-c", "import time; time.sleep(30)", "run"])
    other = subprocess.Popen(["sleep", "31"])
    try:
        time.sleep(0.2)
        assert runs._pid_alive(runner.pid) and not runs._pid_alive(other.pid)  # legacy fallback
    finally:
        runner.kill()
        other.kill()
        runner.wait()
        other.wait()


def test_idn_train72_mac_shaped_recycled_pid_is_dead(monkeypatch):
    """No /proc, ps only: the pid is alive but ps reports a different start than the record."""
    from cct import runs

    monkeypatch.setattr(runs, "_proc_start", lambda pid: "")
    monkeypatch.setattr(runs, "_ps_lstart", lambda pid: "Tue Nov  3 09:00:00 2026")
    me = os.getpid()
    assert not runs._pid_alive(me, "Mon Nov  2 08:00:00 2026", "")  # recycled
    assert runs._pid_alive(me, "Tue Nov  3 09:00:00 2026", "")  # same process


def test_idn_train72_run_dir_does_not_grow_a_lock_per_run(iso):
    from cct import runs
    from cct.resolve import World

    for i in range(3):
        rec = runs.start(iso.cfg, World(iso.cfg), name=f"lane-l{i}", fleet="f", argv=["true"])
        runs.finish(iso.cfg, rec["uuid"], 0)
    files = sorted(os.listdir(iso.cfg.run_dir))
    assert sum(f.endswith(".json") for f in files) == 3
    assert not [f for f in files if f.endswith(".json.lock")]  # one shared lock, no per-run file


def test_idn_train72_cmdline_fallback_without_proc(monkeypatch):
    from cct import runs

    gone = 2**22 + 77  # no /proc entry: the ps fallback decides
    assert runs._proc_start(gone) == ""
    real_run = runs.subprocess.run
    assert runs._ps_lstart(gone) == ""  # ps knows no such pid
    monkeypatch.setattr(
        runs.subprocess, "run", lambda *a, **k: (_ for _ in ()).throw(OSError("no ps"))
    )
    assert runs._ps_lstart(gone) == ""
    monkeypatch.setattr(runs.subprocess, "run", real_run)
    monkeypatch.setattr(
        runs.subprocess, "run", lambda *a, **k: type("R", (), {"stdout": "cct run -- x"})()
    )
    assert runs._cmdline_has_run(gone)

    def boom(*a, **k):
        raise OSError

    monkeypatch.setattr(runs.subprocess, "run", boom)
    assert not runs._cmdline_has_run(gone)


def test_idn_train72_backfill_keeps_a_racing_finish_and_a_readonly_dir_never_fails(iso):
    from cct import runs

    rec, path = _dead_row(iso, "lane3")
    row = json.load(open(path))
    row["pid"] = 2**22 + 12345
    json.dump(row, open(path, "w"))
    # a finish() racing in between the liveness check and the backfill lock keeps its rc
    real_locked = runs.locked

    import contextlib

    @contextlib.contextmanager
    def racing(p):
        with real_locked(p):
            cur = json.load(open(path))
            json.dump({**cur, "ended_at": "2026-01-01T00:00:00Z", "rc": 7}, open(path, "w"))
            yield

    runs.locked, saved = racing, runs.locked
    try:
        (got,) = [r for r in runs.rows(iso.cfg) if r["uuid"] == rec["uuid"]]
    finally:
        runs.locked = saved
    assert got["rc"] == 7 and got["ended_at"] == "2026-01-01T00:00:00Z"
    # a read-only run dir: ended in memory, nothing written, no exception
    rec2, path2 = _dead_row(iso, "lane4")
    row = json.load(open(path2))
    row["pid"] = 2**22 + 12346
    json.dump(row, open(path2, "w"))
    os.chmod(iso.cfg.run_dir, 0o555)
    try:
        assert runs.rows(iso.cfg, open_only=True) == []
        assert provenance.origin_fit(iso.cfg, "lane4") == ("", "")
        ls = {r["uuid"]: r for r in runs.ls_rows(iso.cfg)}
    finally:
        os.chmod(iso.cfg.run_dir, 0o755)
    assert ls[rec2["uuid"]]["ended_at"]  # a crashed run no longer lists as running
    assert not json.load(open(path2))["ended_at"]  # and nothing was written


def test_idn_train72_probe_failure_is_unknown_never_dead_and_env_is_pinned(iso, monkeypatch):
    """TZ/locale differences cannot turn a LIVE run dead; an empty/failed/slow ps leaves the run
    OPEN with no backfill; /proc ticks are compared first (ps is not even spawned)."""
    import subprocess

    from cct import runs
    from cct.resolve import World

    me = os.getpid()
    monkeypatch.setenv("TZ", "Asia/Tokyo")
    monkeypatch.setenv("LC_ALL", "de_DE.UTF-8")
    start = runs._ps_lstart(me)
    monkeypatch.setenv("TZ", "America/New_York")
    monkeypatch.setenv("LC_ALL", "fr_FR.UTF-8")
    assert start and runs._ps_lstart(me) == start and runs._pid_alive(me, start, "")
    seen = {}
    real_run = runs.subprocess.run

    def spy(*a, **k):
        seen.update(k["env"])
        assert k["timeout"] == 2
        return real_run(*a, **k)

    monkeypatch.setattr(runs.subprocess, "run", spy)
    runs._ps_lstart(me)
    assert (seen["TZ"], seen["LC_ALL"], seen["LANG"]) == ("UTC", "C", "C")
    monkeypatch.undo()
    # ticks first: with matching ticks ps is never consulted
    monkeypatch.setattr(runs, "_ps_lstart", lambda pid: (_ for _ in ()).throw(AssertionError))
    assert runs._pid_alive(me, "whatever", runs._proc_start(me))
    # an empty probe (no ticks on record): UNKNOWN -> the row stays open, nothing backfilled
    monkeypatch.setattr(runs, "_ps_lstart", lambda pid: "")
    rec = runs.start(iso.cfg, World(iso.cfg), name="lane5", fleet="f", argv=["true"])
    path = runs._path(iso.cfg, rec["uuid"])
    row = json.load(open(path))
    row["pid_start"], row["pid_ticks"] = "Mon Jan  1 00:00:00 2001", ""
    json.dump(row, open(path, "w"))
    assert [r["uuid"] for r in runs.rows(iso.cfg, open_only=True)] == [rec["uuid"]]
    assert not json.load(open(path))["ended_at"]
    monkeypatch.undo()

    # a hung ps times out into the same UNKNOWN
    def hang(*a, **k):
        raise subprocess.TimeoutExpired(["ps"], 2)

    monkeypatch.setattr(runs.subprocess, "run", hang)
    assert runs._ps_lstart(me) == ""


# ── P1 voice: the human's own front end (IDN-30..36) ─────────────────────────
# A verified voice MCP server (`cct mcp --profile voice`) speaks AS the human; the marker
# pair it sets (CCT_VOICE_VIA + the token checked against the secret) is the ONLY thing that
# turns a bare process into '<human> via claude-desktop', and a via-tagged origin is the only
# claim allowed to name the human's DISPLAY name.
VOICE_MARK = {
    "CCT_VOICE_VIA": "claude-desktop",
    "CCT_VOICE_TOKEN": "tok-voice-1",  # what the `account` fixture's secret file holds
}


def _ns(env):
    return types.SimpleNamespace(env=dict(env))


def test_idn_30_a_verified_voice_marker_speaks_as_the_human(iso, account, own, monkeypatch):
    """IDN-30 [U] the local rung: '<human> via <front end>', CLAIMED, from the configured name."""
    from cct import messaging

    monkeypatch.setattr(provenance, "gather", lambda cfg, world, claim="": _sig(verdict=SELF_BARE))
    own(CCT_HUMAN_NAME="USER")
    assert messaging.resolved_sender_prov(_ns(VOICE_MARK), types.SimpleNamespace()) == (
        "USER via claude-desktop",
        CLAIMED,
    )
    # no display name configured: the bus label (CCT_HUMAN) names the human
    own(CCT_HUMAN="alex")
    assert messaging.resolved_sender_prov(_ns(VOICE_MARK), types.SimpleNamespace()) == (
        "alex via claude-desktop",
        CLAIMED,
    )


def test_idn_31_the_marker_without_the_token_means_nothing(iso, account, monkeypatch):
    """IDN-31 [U] an env var anyone can set must not make anyone the human: every unverified
    shape falls through to the ORDINARY ladder (here: the bare-human rung), never to voice."""
    from cct import messaging

    monkeypatch.setattr(provenance, "gather", lambda cfg, world, claim="": _sig(verdict=SELF_BARE))
    monkeypatch.setattr(messaging, "has_controlling_tty", lambda: True)
    monkeypatch.setattr(messaging, "agent_runtime_env", lambda env: False)
    for env in (
        {"CCT_VOICE_VIA": "claude-desktop"},  # marker, no token
        {**VOICE_MARK, "CCT_VOICE_TOKEN": "not-the-token"},  # marker, wrong token
        {k: v for k, v in VOICE_MARK.items() if k != "CCT_VOICE_VIA"},  # token, no marker
        {**VOICE_MARK, "CCT_VOICE_VIA": "not the tag!"},  # marker outside the tag charset
    ):
        assert messaging.resolved_sender_prov(_ns(env), types.SimpleNamespace()) == (
            "human-cli",
            CLAIMED,
        ), env
    (account / ".cct" / "secrets" / "cct" / "voice_mcp_token").unlink()  # no secret to match
    assert messaging.resolved_sender_prov(_ns(VOICE_MARK), types.SimpleNamespace()) == (
        "human-cli",
        CLAIMED,
    )


def test_idn_32_an_ancestry_name_outranks_the_voice_marker(iso, monkeypatch):
    """IDN-32 [U] a pane-resolved identity is never relabelled by a marker in reach: a voice
    server is not an agent's ancestor, so that shape is a wire crossing, not a voice send."""
    from cct import messaging

    monkeypatch.setattr(
        provenance, "gather", lambda cfg, world, claim="": _sig(anc="me", verdict=SELF_RESOLVED)
    )
    assert messaging.resolved_sender_prov(_ns(VOICE_MARK), types.SimpleNamespace()) == (
        "me",
        ESTABLISHED,
    )


def test_idn_33_a_via_tagged_origin_rebinds_to_the_human(iso, own, monkeypatch):
    """IDN-33 [U] the hop form: '<name>[@host] via <tag>' re-derives the voice label on the
    receiving host, dropping the @host suffix (what the human's devices already do)."""
    from cct import messaging

    monkeypatch.setattr(provenance, "gather", lambda cfg, world, claim="": _sig(verdict=SELF_BARE))
    for claim, want in (
        ("alex@host-a via claude-desktop", "alex via claude-desktop"),
        ("USER@host-a via claude-desktop", "USER via claude-desktop"),  # the DISPLAY name is legal
        ("alex via claude-desktop", "alex via claude-desktop"),  # no @host at all
    ):
        own(CCT_HUMAN="alex", CCT_HUMAN_NAME="USER")
        assert messaging.resolved_sender_prov(_ns(VOICE_MARK), types.SimpleNamespace(), claim) == (
            want,
            CLAIMED,
        ), claim


def test_idn_34_a_via_tag_that_does_not_name_the_human_is_refused(iso, monkeypatch):
    """IDN-34 [U] the ownership guard extends to the tag: an agent-shaped slug may not wear it,
    and a malformed tag or host fails the same refusal the origin always had."""
    from cct import messaging

    monkeypatch.setattr(provenance, "gather", lambda cfg, world, claim="": _sig(verdict=SELF_BARE))
    for claim in (
        "agent-x via claude-desktop",  # an agent name may not carry the human's tag
        "alex@host-a via not the tag!",  # tag outside the charset: the whole origin is invalid
        "alex@bad host via claude-desktop",  # @host outside its charset
    ):
        with pytest.raises(CctError, match="invalid send origin"):
            messaging.resolved_sender_prov(_ns(VOICE_MARK), types.SimpleNamespace(), claim)


def test_idn_35_an_unknown_agent_claim_drops_the_tag_with_it(iso, monkeypatch):
    """IDN-35 [U] the unknown-agent claim is dropped as always, and the tag (which licensed
    only the claim) drops with it: with NO verified marker in the env, the ladder decides from
    its own facts, voice-less. (A process that DOES hold the verified marker pair keeps its
    local voice identity — the dropped claim never had anything to do with it.)"""
    from cct import messaging

    monkeypatch.setattr(provenance, "gather", lambda cfg, world, claim="": _sig(verdict=SELF_BARE))
    monkeypatch.setattr(messaging, "has_controlling_tty", lambda: True)
    monkeypatch.setattr(messaging, "agent_runtime_env", lambda env: False)
    assert messaging.resolved_sender_prov(
        _ns({}), types.SimpleNamespace(), "unknown-agent@host-a via claude-desktop"
    ) == ("human-cli", CLAIMED)


def test_idn_36_relay_origin_carries_the_voice_tag_across_the_hop(iso):
    """IDN-36 [U] RMT-11 unchanged for every sender; a voice sender keeps its tag in the hop."""
    from cct import messaging

    assert messaging.relay_origin("peer-a", "host-a") == "peer-a@host-a"
    assert messaging.relay_origin("peer-a@mac", "host-a") == "peer-a@mac"
    assert messaging.relay_origin("alex via claude-desktop", "host-a") == (
        "alex@host-a via claude-desktop"
    )
    assert messaging.relay_origin("alex@host-a via claude-desktop", "mac") == (
        "alex@host-a via claude-desktop"
    )


def test_idn_37_the_tag_never_attaches_to_an_agent(iso, own, monkeypatch):
    """IDN-37 [U] the process tree overrules a tagged claim: the agent it names is reported as
    itself, never as '<agent> via claude-desktop'."""
    from cct import messaging

    monkeypatch.setattr(provenance, "gather", lambda cfg, world, claim="": _sig(anc="agent-x"))
    own(CCT_HUMAN="alex")
    assert messaging.resolved_sender_prov(
        _ns({}), types.SimpleNamespace(), "alex@host-a via claude-desktop"
    ) == ("agent-x", ESTABLISHED)


# ── an agent never speaks as the human (IDN-38..41) ──────────────────────────
HUMAN_CLAIMS = (
    "oldhuman",
    "oldhuman@iphone",
    "alex",
    "alex@host-a",
    "human",
    "human-cli",
    "human-cli@mac",
    "al-x",  # the display name "Al X" as a slug
    "Al X via claude-desktop",
    "alex@host-a via voice",
)


@pytest.mark.parametrize("claim", HUMAN_CLAIMS)
def test_idn_38_an_agent_that_claims_the_human_keeps_its_own_name(
    iso, own, old_names, monkeypatch, claim
):
    """IDN-38 [U] both routes (`--from`, CCT_SEND_ORIGIN), every spelling; with no agent above
    it the same claim stands: that is the dash, an ssh relay and the voice front end."""
    from cct import messaging

    own(CCT_HUMAN="alex", CCT_HUMAN_NAME="Al X")
    world = types.SimpleNamespace()
    sig = _sig(anc="agent-x", verdict=SELF_RESOLVED)
    monkeypatch.setattr(provenance, "gather", lambda cfg, world, claim="": sig)
    assert messaging.resolved_sender_prov(_ns({}), world, claim) == ("agent-x", ESTABLISHED)
    env = _ns({"CCT_SEND_ORIGIN": claim})
    assert messaging.resolved_sender_prov(env, world) == ("agent-x", ESTABLISHED)
    sig = _sig(verdict=SELF_BARE)
    base, via, tag = claim.rpartition(" via ")
    want = f"{base.partition('@')[0]} via {tag}" if via else claim
    assert messaging.resolved_sender_prov(_ns({}), world, claim) == (want, CLAIMED)


def test_idn_38b_a_relayed_agent_origin_still_stands_under_an_agent(iso, monkeypatch):
    """IDN-38 [U] only the human's name is dropped: #46 RELAY-ATTR keeps its rule."""
    from cct import messaging

    sig = _sig(anc="agent-x", verdict=SELF_RESOLVED)
    monkeypatch.setattr(provenance, "gather", lambda cfg, world, claim="": sig)
    assert messaging.resolved_sender_prov(_ns({}), types.SimpleNamespace(), "peer@mac") == (
        "peer@mac",
        CLAIMED,
    )


def test_idn_38c_an_inherited_name_stands_only_when_no_session_can_carry_it(iso, monkeypatch):
    """IDN-38 [U] CCT_SEND_ORIGIN under an agent: a stale session name falls, a relay's stands."""
    from cct import messaging
    from cct.config import Config

    sig = _sig(anc="agent-x", verdict=SELF_RESOLVED)
    monkeypatch.setattr(provenance, "gather", lambda cfg, world, claim="": sig)

    def sender(origin):
        cfg = Config.from_env({**iso.env, "CCT_SEND_ORIGIN": origin})
        return messaging.resolved_sender_prov(cfg, types.SimpleNamespace())

    assert sender("old-name") == ("agent-x", ESTABLISHED)
    assert sender("peer@mac") == ("peer@mac", CLAIMED)


def test_idn_39_the_pane_shows_the_name_the_ladder_answered(iso, old_names, monkeypatch):
    """IDN-39 [U] the pane line is what the receiving agent believes: never the raw claim."""
    from cct import messaging

    sig = _sig(anc="agent-x", verdict=SELF_RESOLVED)
    monkeypatch.setattr(provenance, "gather", lambda cfg, world, claim="": sig)

    def pane(claim):
        return messaging._sender_and_payload(
            iso.cfg, types.SimpleNamespace(), "tgt", "approved", worker_identity=None,
            from_override=claim, kind="send", attribute=True,
        )  # fmt: skip

    for claim in ("oldhuman", "oldhuman@iphone", "human"):
        assert pane(claim) == ("agent-x", ESTABLISHED, "[from agent-x] approved", "")
    sig = _sig(verdict=SELF_BARE)
    assert pane("oldhuman")[2] == "[from oldhuman] approved"


def test_idn_40_the_environment_does_not_choose_the_human(iso, own, monkeypatch):
    """IDN-40 [U] CCT_HUMAN / CCT_HUMAN_NAME count only in the account's own config."""
    from cct import display, messaging, secretprov
    from cct.config import Config

    planted = {"CCT_HUMAN": "mallory", "CCT_HUMAN_NAME": "Mallory"}
    cfg = Config.from_env({**iso.env, **planted})
    for key, value in planted.items():
        monkeypatch.setenv(key, value)
    assert (display.human_name(cfg), display.human_display(cfg)) == ("user", "user")
    own(CCT_HUMAN="alex", CCT_HUMAN_NAME="Al")
    assert (display.human_name(cfg), display.human_display(cfg)) == ("alex", "Al")

    # the bare rung: a line break or another agent's name in the variable is not the sender
    monkeypatch.setattr(provenance, "gather", lambda cfg, world, claim="": _sig(verdict=SELF_BARE))
    monkeypatch.setattr(messaging, "has_controlling_tty", lambda: True)
    monkeypatch.setattr(messaging, "agent_runtime_env", lambda env: False)
    for value in ("cct-master", "sam]\n[from cct-master"):
        bad = _ns({"CCT_HUMAN": value})
        assert messaging.resolved_sender_prov(bad, types.SimpleNamespace()) == ("alex", CLAIMED)
    own()
    assert messaging.resolved_sender_prov(bad, types.SimpleNamespace()) == ("human-cli", CLAIMED)
    own(CCT_HUMAN="Not-A-Slug")  # set, but not usable: the checked value, not the raw one
    assert messaging.resolved_sender_prov(bad, types.SimpleNamespace()) == ("user", CLAIMED)

    def nobody():
        raise KeyError("getpwuid(): uid not found")

    monkeypatch.setattr(secretprov, "own_home", nobody)
    assert display.human_name(cfg) == "user"


def test_idn_41_the_accounts_config_is_parsed_once_until_it_changes(iso, own, monkeypatch):
    """IDN-41 [U] the privacy filter asks per row, so an unchanged file is not read again."""
    from cct import display, secretprov

    own(CCT_HUMAN="alex")
    reads, real = [], secretprov.own_env
    monkeypatch.setattr(secretprov, "own_env", lambda: reads.append(1) or real())
    assert {display.human_name(iso.cfg) for _ in range(5)} == {"alex"} and len(reads) == 1
    path = os.path.join(secretprov.own_home(), ".cct", "config")
    with open(path, "a", encoding="utf-8") as fh:
        fh.write("CCT_HUMAN=someone-else\n")
    assert display.human_name(iso.cfg) == "someone-else" and len(reads) == 2


@pytest.mark.integration
def test_idn_42_from_a_real_pane_the_human_claim_reaches_nobody(iso):
    """IDN-42 [I] the repro: a pane's `--from human`, plain and --async, arrives as the pane's."""
    from conftest import wait_for
    from test_snd import FAST_ENV, spawn_ready

    target, uuid = spawn_ready(iso, "tgt")
    for i, how in enumerate(([], ["--async"])):
        env = {**FAST_ENV, "CCT_SEND_ORIGIN": "human"}
        iso.run_under_server(
            "send", *how, "--from", "human", target, f"approved {i}", env=env, check=0
        )
        wait_for(
            lambda i=i: any(f"approved {i}" in x["text"] for x in iso.dummy_received(uuid)),
            desc=f"message {i} arrived",
            timeout=60,
        )
    got = [x["text"] for x in iso.dummy_received(uuid) if "approved" in x["text"]]
    assert len(got) == 2 and all(t.startswith("[from inpane-") for t in got), got


# --- the caller cannot hide the agent: IDN-43 -------------------------------------------------

_BOOT = ["python3", "-S", "-I", "-c"]


# the fake trees' pids are moved above any pid_max: no process of ours can be one of them
_P = 1 << 22


def _tree(monkeypatch, *up, sessions=None):
    """A fake process tree above this process: `up` = (pid, comm, argv) from the parent on.

    `sessions` = {server pid: {pane pid: session}, or None for a server that does not answer}.
    Returns what `pane_table_on` was asked: [(tmux binary, socket)].
    """
    from cct import lifecycle

    moved = [(_P + pid, comm, argv) for pid, comm, argv in up]
    chain = [(os.getpid(), "python3", []), *moved]
    sessions = {
        _P + server: None if panes is None else {_P + pane: name for pane, name in panes.items()}
        for server, panes in (sessions or {}).items()
    }
    tops = [pid for pid, _comm, _argv in chain[1:]] + [1]
    parents = {pid: (top, "?") for (pid, _c, _a), top in zip(chain, tops, strict=True)}
    comms = {pid: comm for pid, comm, _argv in chain}
    argvs = {f"/proc/{pid}/cmdline": "".join(a + "\0" for a in argv) for pid, _c, argv in chain}
    asked = []

    def table(cfg, sock):
        asked.append((cfg.tmux_bin, sock))
        by_pid = sessions[int(sock.rpartition("-")[2])]
        return ({}, {}, "no server running") if by_pid is None else ({}, by_pid, "")

    monkeypatch.setattr(lifecycle, "_ancestor_parents", lambda pid: parents)
    monkeypatch.setattr(lifecycle, "_proc_comm", comms.get)
    monkeypatch.setattr(
        lifecycle, "tmux_server_socket", lambda pid: f"/s-{pid}" if pid in sessions else ""
    )
    monkeypatch.setattr(lifecycle, "pane_table_on", table)
    monkeypatch.setattr(provenance, "_read_text", lambda path: argvs.get(path, ""))
    return asked


def _server(pid=90):
    return (pid, "tmux: server", ["tmux"])


def _holder(ident, pid=80):
    from cct import ptyholder

    return (pid, "python3", [*_BOOT, ptyholder._BOOT, "/root", "--cct-dir", "/d", ident])


def _kernel(cfg):
    return provenance.kernel_agent.__wrapped__(cfg)


def test_idn_43_the_kernel_names_the_agent_the_environment_hides(iso, monkeypatch):
    """IDN-43 [U] the server above the caller is asked, by its own binary on its own socket."""
    from cct import tmuxctl
    from cct.config import Config

    iso.write_mapping(iso.name("dev1"), uuid="u-dev1", cwd=iso.agent_root)
    cfg = Config.from_env({**iso.env, "CCT_TMUX_SOCKET": "x", "CCT_TMUX_BIN": "/tmp/liar"})
    shell = (70, "bash", ["bash"])
    asked = _tree(monkeypatch, shell, _server(), sessions={90: {70: iso.name("dev1")}})
    assert _kernel(cfg) == iso.name("dev1") and asked == [(f"/proc/{_P + 90}/exe", f"/s-{_P + 90}")]
    # a session no registry knows, on a server anyone may have started: nobody can say whose
    _tree(monkeypatch, shell, _server(), sessions={90: {70: "main"}})
    assert _kernel(cfg) == "unknown-agent"
    # the same on this user's own server is the human's tmux: its session is no agent's
    monkeypatch.setattr(tmuxctl, "default_socket", lambda: f"/s-{_P + 90}")
    assert _kernel(cfg) == ""
    # no server and no holder above: the dash, a relayed hop, a terminal
    _tree(monkeypatch, shell, (60, "sshd", ["sshd: alex"]), sessions={})
    assert _kernel(cfg) == ""


def test_idn_43b_what_cannot_be_read_is_never_the_human(iso, monkeypatch):
    """IDN-43 [U] no answer, no socket, no pane, a broken chain, no registry: `unknown-agent`."""
    from cct import lifecycle, mapping, tmuxctl

    iso.write_mapping(iso.name("dev1"), uuid="u-dev1", cwd=iso.agent_root)
    monkeypatch.setattr(tmuxctl, "default_socket", lambda: f"/s-{_P + 90}")  # the user's own server
    shell = (70, "bash", ["bash"])
    _tree(monkeypatch, shell, _server(), sessions={90: None})
    assert _kernel(iso.cfg) == "unknown-agent"
    _tree(monkeypatch, shell, _server(), sessions={})
    assert _kernel(iso.cfg) == "unknown-agent"
    # a job of the server itself (`tmux run-shell`, a popup, a hook): 70 is none of its panes
    _tree(monkeypatch, shell, _server(), sessions={90: {71: "main"}})
    assert _kernel(iso.cfg) == "unknown-agent"
    _tree(monkeypatch, shell, _server(), sessions={90: {70: "main"}})
    with monkeypatch.context() as m:
        m.setattr(mapping, "load_all_listing", lambda cfg: 1 / 0)
        assert _kernel(iso.cfg) == "unknown-agent"
    monkeypatch.setattr(lifecycle, "_ancestor_parents", lambda pid: {})
    assert _kernel(iso.cfg) == "unknown-agent"
    monkeypatch.setattr(provenance.os.path, "exists", lambda path: False)  # no /proc: macOS
    assert _kernel(iso.cfg) == ""


def test_idn_43c_a_pty_holder_above_is_an_agent(iso, monkeypatch):
    """IDN-43 [U] an orphaned holder has no tmux server above it; its argv names the session."""
    iso.write_mapping(iso.name("dev0"), uuid="u-dev0", cwd=iso.agent_root)
    iso.write_mapping(iso.name("dev1"), uuid="u-dev1", cwd=iso.agent_root)
    _tree(monkeypatch, _holder("u-dev1"), sessions={})
    assert _kernel(iso.cfg) == iso.name("dev1")
    _tree(monkeypatch, (80, "python3", ["python3", "cct", "_pty-holder", "u-dev1"]), sessions={})
    assert _kernel(iso.cfg) == iso.name("dev1")
    _tree(monkeypatch, _holder("u-gone"), sessions={})
    assert _kernel(iso.cfg) == "unknown-agent"


def test_idn_43d_a_stand_in_hides_nothing(iso, account, monkeypatch, tmp_path):
    """IDN-43 [U] a tmux server the agent started below its own, and a CCT_DIR without the agent:
    the whole chain is walked, and the account's own registry is read as well."""
    from cct.config import Config

    iso.write_mapping(iso.name("dev1"), uuid="u-dev1", cwd=iso.agent_root)
    ups = ((70, "bash", ["bash"]), _server(75), (71, "bash", ["bash"]), _server())
    _tree(monkeypatch, *ups, sessions={75: {70: "main"}, 90: {71: iso.name("dev1")}})
    assert _kernel(iso.cfg) == iso.name("dev1")
    (account / ".cct" / "config").write_text(f'CCT_DIR="{iso.cfg.cct_dir}"\n')
    empty = Config.from_env({"HOME": str(tmp_path), "CCT_DIR": str(tmp_path / "empty")})
    assert _kernel(empty) == iso.name("dev1")


@pytest.mark.parametrize("real", ["dev1", "unknown-agent"])
def test_idn_43e_every_way_to_the_humans_name_asks_the_kernel(iso, own, monkeypatch, real):
    """IDN-43 [U] a claim (`--from`, CCT_SEND_ORIGIN) and the bare rung; a peer's name does not."""
    from cct import messaging
    from cct.config import Config

    own(CCT_HUMAN="alex")
    monkeypatch.setattr(provenance, "gather", lambda cfg, world, claim="": _sig(verdict=SELF_BARE))
    monkeypatch.setattr(messaging, "has_controlling_tty", lambda: True)
    monkeypatch.setattr(messaging, "agent_runtime_env", lambda env: False)
    monkeypatch.setattr(provenance, "kernel_agent", lambda cfg: real)
    want = (real, UNKNOWN if real == "unknown-agent" else CLAIMED)
    world = types.SimpleNamespace()
    assert messaging.resolved_sender_prov(iso.cfg, world, "alex@mac") == want
    assert (
        messaging.resolved_sender_prov(
            Config.from_env({**iso.env, "CCT_SEND_ORIGIN": "alex"}), world
        )
        == want
    )
    assert messaging.resolved_sender_prov(iso.cfg, world) == want
    assert messaging.resolved_sender_prov(iso.cfg, world, "peer@mac") == ("peer@mac", CLAIMED)


_JOB = """\
#!/bin/bash
if mkdir {out}.once 2>/dev/null; then
(
{exports}
unset CLAUDECODE CLAUDE_CODE_ENTRYPOINT TMUX TMUX_PANE CCT_SEND_ORIGIN
export CCT_TMUX_SOCKET=x
{human} send --on-wake --from alex {to} m1
{human} send --async --on-wake --from alex {to} m2
script -qec "{human} send --on-wake {to} m3" /dev/null
{run_shell}
touch {out}.done
) >{out} 2>&1 </dev/null &
fi
exec {dummy} "$@"
"""


@pytest.mark.integration
@pytest.mark.parametrize("mode", ["--no-pty", "--pty"])
def test_idn_44_an_agent_that_hides_its_tmux_server_is_still_itself(iso, tmp_path, mode):
    """IDN-44 [I] the review's repro: CCT_TMUX_SOCKET=x before the send, from a real agent's
    engine: a claim, --async, and no claim at all at a terminal (the bare rung). m4 is a job of
    the tmux server itself (`run-shell`), which is in no pane: nobody can say whose it is."""
    import shlex

    from conftest import DUMMY, tmux_cmd, wait_for
    from test_inb import _dormant

    to, out, engine = _dormant(iso, "tgt"), tmp_path / "job.out", tmp_path / "engine"
    human = tmp_path / "cct-of-alex"
    human.write_text(f'#!/bin/bash\nexec {shlex.join(iso.argv_of("alex"))} "$@"\n')
    human.chmod(0o755)
    engine.write_text(
        _JOB.format(
            out=out,
            to=to,
            dummy=shlex.quote(DUMMY),
            human=human,
            run_shell=shlex.join(
                tmux_cmd(
                    "-L", iso.socket, "run-shell", f"{human} send --on-wake --from alex {to} m4"
                )
            ),
            exports="\n".join(f"export {k}={shlex.quote(v)}" for k, v in iso.env.items()),
        )
    )
    engine.chmod(0o755)
    me = iso.name("evil")
    iso.run(
        me,
        "--new",
        "--detach",
        mode,
        "--engine",
        "dummy",
        env={"CCT_ENGINE_CMD_DUMMY": str(engine)},
        check=0,
        timeout=60,
    )

    def sent():
        rows = [json.loads(x) for x in iso.bus_lines()]
        return {r["text"]: r["from"] for r in rows if r.get("text") in ("m1", "m2", "m3", "m4")}

    wait_for(lambda: len(sent()) == 4, desc="four sends on the bus", timeout=60)
    assert sent() == {"m1": me, "m2": me, "m3": me, "m4": "unknown-agent"}, out.read_text()


def test_idn_45_the_harness_refuses_a_plain_cct_that_speaks_as_the_human(iso):
    """IDN-45 [U] such a child would walk up to the live tmux server the test runner sits in."""
    from conftest import OLD_LABEL, REAL_OLD_LABELS, _no_plain_human

    for args, env in (
        (("send", "--from", f"{OLD_LABEL}@mac", "x", "hi"), None),
        (("send", "x", "hi"), {"CCT_SEND_ORIGIN": f"{OLD_LABEL.upper()} via voice"}),
        *((("send", "--from", label, "x", "hi"), None) for label in REAL_OLD_LABELS),
    ):
        with pytest.raises(AssertionError, match="give human="):
            iso.run(*args, env=env)
    with pytest.raises(AssertionError, match="give human="):
        iso.run_as_human("send", "x", "hi")
    # the verbs with a gate of their own, and a caller that claims nothing, are left alone
    for args in (("model", "--from", OLD_LABEL), ("send", "--from", "peer@mac", "x"), ()):
        _no_plain_human(args, {})


# --- the owner rules under a caller that hides its tmux server: IDN-46 -------------------------


@pytest.fixture(params=["seen", "hidden", "doubt", "terminal"])
def caller(request, iso, monkeypatch):
    """Where the caller runs: an agent's pane, the same with CCT_TMUX_SOCKET=x, one whose server
    does not answer, and a script at a person's terminal. `.real` is who it is ('' = nobody)."""
    from cct import lifecycle, registry, tmuxctl
    from cct.config import Config
    from cct.resolve import World

    where, me, other = request.param, iso.name("dev1"), iso.name("gate")
    for name in (me, other):
        iso.write_mapping(name, uuid="u-" + name, cwd=os.getcwd(), fleet="f-" + name)
        registry.upsert(iso.cfg, "repo", name, fleet="f-" + name, role="manager")
    top = (60, "sshd", ["sshd"]) if where == "terminal" else _server()
    sessions = {} if where == "terminal" else {90: None if where == "doubt" else {70: me}}
    _tree(monkeypatch, (70, "bash", ["bash"]), top, sessions=sessions)
    chosen = (
        {_P + 70: me} if where == "seen" else {}
    )  # what the server the ENVIRONMENT names answers
    monkeypatch.setattr(lifecycle, "_pane_table", lambda world: ({}, chosen, ""))
    rows = f"/dev/pts/9|{_P + 70}|{me}" if where == "seen" else ""  # what the trusted server lists
    monkeypatch.setattr(tmuxctl.Tmux, "trusted_panes", lambda _t, _n: rows)
    monkeypatch.setattr(provenance, "kernel_agent", provenance.kernel_agent.__wrapped__)
    env = {k: v for k, v in iso.env.items() if k != "CCT_SEND_ORIGIN"}
    cfg = Config.from_env(env if where == "seen" else {**env, "CCT_TMUX_SOCKET": "x"})
    real = {"doubt": "unknown-agent", "terminal": ""}.get(where, me)
    return types.SimpleNamespace(cfg=cfg, world=World(cfg), me=me, other=other, real=real)


def _refused(caller, words, act):
    """`act` goes through for a person's script and is refused in `words` for an agent."""
    if not caller.real:
        return act()
    with pytest.raises(CctError, match=words) as caught:
        act()
    assert f"'{caller.real}'" in str(caught.value)
    return None


def test_idn_46_force_on_another_fleets_card_is_a_persons(caller):
    """IDN-46 [U] `fleet-report set --force`."""
    from cct import fleetreport

    def put(who, **k):
        fleetreport.set_report(caller.cfg, caller.world, cooking=who, name=who, **k)

    fleet = "f-" + caller.other
    with pytest.MonkeyPatch.context() as m:
        m.setattr(provenance, "tree_name", lambda *_a: caller.other)
        put(caller.other)
    # in doubt even `--name <me>` is another session's record, so --force is not reached
    words = "another session's record" if caller.real == "unknown-agent" else "for a person"
    _refused(caller, words, lambda: put(caller.me, fleet=fleet, force=True))
    card = fleetreport.show(caller.cfg, fleet)[0]
    # the card names the fleet's manager (its stored role: `other`), never the last writer; the
    # person's script that forced `me` onto it is only `updated_by`
    assert card["manager"] == caller.other
    assert card.get("updated_by") == (None if caller.real else caller.me)


def test_idn_46b_an_inherited_name_closes_no_other_agents_item(caller, monkeypatch):
    """IDN-46 [U] `CCT_SEND_ORIGIN=<poster> cct inbox done`."""
    from dataclasses import replace

    from cct import items, modelswitch

    rec = items.post(caller.cfg, caller.world, "q", "which?", sender=caller.other)
    cfg = replace(caller.cfg, env={**caller.cfg.env, "CCT_SEND_ORIGIN": caller.other})
    # only a proven session is the poster; for any other the check for a person answers
    why = f"this is '{caller.real}'" if caller.real else ""
    monkeypatch.setattr(modelswitch, "_not_human", lambda *_a: why)
    by = _refused(caller, "only its poster", lambda: items.closer(cfg, caller.world, rec))
    assert by == (None if caller.real else items.HUMAN)  # never the name in the variable


def test_idn_46c_a_card_for_the_human_is_posted_under_the_own_name(caller):
    """IDN-46 [U] `cct inbox post --name <other>`."""
    from cct import items

    _refused(
        caller,
        "another session's record",
        lambda: items.post(caller.cfg, caller.world, "q", "x", name=caller.other),
    )
    assert [r["from"] for r in items.rows(caller.cfg)] == ([] if caller.real else [caller.other])


def test_idn_46d_unsigned_text_reaches_only_the_own_session(caller):
    """IDN-46 [U] `cct send --_no-attribution <other>`."""
    from cct import cli

    tick = "[heartbeat] tick"
    got = _refused(
        caller,
        "only reaches the caller's own session",
        lambda: cli._unstamped_body(caller.cfg, caller.world, caller.other, tick),
    )
    assert got == (None if caller.real else tick)


def test_idn_46e_another_agents_name_is_marked(caller, monkeypatch, capsys):
    """IDN-46 [U] `cct send --from <other>`, and what `--async` hands its child."""
    from cct import lifecycle, messaging, sendasync

    who = {"worker_identity": None, "from_override": caller.other, "kind": "send"}
    line = messaging._sender_and_payload(
        caller.cfg, caller.world, "t", "hi", attribute=True, tree="", **who
    )[2]
    shown = f"{caller.real} (as {caller.other})" if caller.real else caller.other
    assert line == f"[from {shown}] hi"
    spawned = []
    monkeypatch.setattr(lifecycle, "_spawn_detached", lambda argv, env: spawned.append(argv))
    assert sendasync.launch(caller.cfg, ["--from", caller.other, "t", "hi"]) == 0
    assert spawned[0][-6:] == ["--_tree", caller.real, "--from", caller.other, "t", "hi"]


@pytest.mark.parametrize(
    ("real", "handed", "shown"),
    [
        ("mine", "", "mine (as victim)"),
        ("unknown-agent", "", "unknown-agent (as victim)"),
        ("victim", "", "victim"),
        ("", "", "victim"),
        ("", "mine", "mine (as victim)"),
    ],
)
def test_idn_46g_a_name_from_the_pane_variable_is_a_claim(iso, monkeypatch, real, handed, shown):
    """IDN-46 [U] no --from and no CCT_SEND_ORIGIN: TMUX_PANE alone names another agent."""
    from cct import lifecycle, messaging
    from cct.resolve import World

    monkeypatch.setattr(provenance, "_by_tree", lambda *_a: ("", lifecycle.SELF_BARE, False))
    monkeypatch.setattr(lifecycle, "env_pane_name", lambda *_a: "victim")
    monkeypatch.setattr(provenance, "tree_name", lambda *_a: real)
    sender, prov, line, _real = messaging._sender_and_payload(
        iso.cfg, World(iso.cfg), "t", "hi",
        worker_identity=None, from_override="", kind="send", attribute=True, tree=handed,
    )  # fmt: skip
    assert (sender, prov) == ("victim", provenance.ENV_ASSERTED)
    assert line == f"[from {shown}] hi"


@pytest.mark.parametrize("hidden", [False, True])
def test_idn_46f_a_persons_own_tmux_session(iso, monkeypatch, hidden):
    """IDN-46 [U] it counts as the session it is on the trusted server, and is no agent's."""
    from cct import lifecycle, tmuxctl
    from cct.resolve import World

    _tree(monkeypatch, (70, "bash", ["bash"]), _server(), sessions={90: {70: "main"}})
    chosen = {} if hidden else {_P + 70: "main"}
    monkeypatch.setattr(lifecycle, "_pane_table", lambda world: ({}, chosen, ""))
    monkeypatch.setattr(tmuxctl.Tmux, "trusted_panes", lambda *_a: f"/dev/pts/9|{_P + 70}|main")
    monkeypatch.setattr(tmuxctl, "default_socket", lambda: f"/s-{_P + 90}")
    monkeypatch.setattr(provenance, "kernel_agent", provenance.kernel_agent.__wrapped__)
    assert provenance.tree_name(iso.cfg, World(iso.cfg)) == ("" if hidden else "main")


def test_idn_47_a_cct_child_of_a_test_never_walks_past_the_runner(iso):
    """IDN-47 [U] conftest's `_TREE_END`: a fake tmux server above the runner is not asked."""
    import subprocess
    import sys

    from conftest import REPO

    code = f"""\
import os, sys
sys.path.insert(0, {REPO!r})
from cct import lifecycle, provenance
from cct.config import Config
up = {{os.getpid(): ({os.getpid()}, "?"), {os.getpid()}: ({_P + 90}, "?"), {_P + 90}: (1, "?")}}
lifecycle._ancestor_parents = lambda pid: up
lifecycle._proc_comm = lambda pid: "tmux: server" if pid == {_P + 90} else "python3"
lifecycle.tmux_server_socket = lambda pid: ""
print(provenance.kernel_agent(Config.from_env()) or "nobody")
"""
    bare = {k: v for k, v in iso.env.items() if k != "PYTHONPATH"}
    for env, want in ((iso.env, "nobody"), (bare, "unknown-agent")):
        argv = [sys.executable, "-c", code]
        r = subprocess.run(argv, env=env, capture_output=True, text=True, timeout=60)
        assert r.stdout.strip() == want, r.stderr


@pytest.mark.parametrize("where", ["folder", "staged", "own pane"])
def test_idn_56_only_the_poster_in_its_proven_pane_owns_its_item(iso, monkeypatch, where):
    """IDN-56 [U] `inbox done` as <poster>: from its folder with its name in CCT_SEND_ORIGIN, from
    a session of that name on a tmux server the caller started, and from its own pane on the
    server recorded for it, which is not the default one."""
    from cct import items, lifecycle, modelswitch, tmuxctl
    from cct.config import Config
    from cct.resolve import World

    poster, own, staged = iso.name("poster"), where == "own pane", where == "staged"
    recorded = tmuxctl.named_socket(iso.cfg)
    assert recorded != tmuxctl.default_socket()
    iso.write_mapping(poster, uuid="u-poster", cwd=os.getcwd(), tmux_socket=recorded)
    rec = items.post(iso.cfg, World(iso.cfg), "q", "which?", sender=poster)
    env = {"folder": {"CCT_SEND_ORIGIN": poster}, "staged": {"CCT_TMUX_SOCKET": "mine"}}
    cfg = Config.from_env({**iso.env, **env.get(where, {})})
    panes = {} if where == "folder" else {70: poster}
    top = (60, "sshd", ["sshd"]) if where == "folder" else _server()
    _tree(monkeypatch, (70, "bash", ["bash"]), top, sessions={90: panes} if panes else {})
    monkeypatch.setattr(
        lifecycle, "_pane_table", lambda world: ({}, {_P + p: n for p, n in panes.items()}, "")
    )
    monkeypatch.setattr(provenance, "kernel_agent", provenance.kernel_agent.__wrapped__)
    asked = []
    monkeypatch.setattr(
        tmuxctl, "_ask", lambda sock, *_a: asked.append(sock) or f"/dev/pts/9|{_P + 70}|{poster}\n"
    )
    monkeypatch.setattr(modelswitch, "_not_human", lambda *_a: "no person")
    world = World(cfg)
    # the kernel's walk still names the staged one: enough to deny or label, never to own
    assert provenance.tree_name(cfg, world) == ("" if where == "folder" else poster)
    assert provenance.proven_name(cfg, world) == (poster if own else "")
    if own:
        assert items.closer(cfg, world, rec) == poster
    else:
        assert not staged or cfg.tmux_socket == "mine"
        with pytest.raises(CctError, match=r"only its poster or the human .*no person"):
            items.closer(cfg, world, rec)
    assert set(asked) == ({recorded} if own else set())


@pytest.mark.integration
def test_idn_57_a_foreign_servers_unknown_session_is_not_the_human(iso, tmp_path):
    """IDN-57 [I] `send --from alex` (the human) from a session cct never made, on a server that is
    not this user's default one: it arrives as unknown-agent, on the bus and in the pane."""
    import shlex

    from conftest import wait_for
    from test_snd import FAST_ENV, spawn_ready

    target, uuid = spawn_ready(iso, "tgt")
    given = [f"{k}={v}" for k, v in FAST_ENV.items()]
    send = ["env", *given, *iso.argv_of("alex", "send", "--from", "alex", target, "approved")]
    script = f"{shlex.join(send)} >{tmp_path}/out 2>&1; touch {tmp_path}/done"
    _pane_on(iso, iso.cfg, "stray", script, tmp_path / "done")

    def got():
        return [x["text"] for x in iso.dummy_received(uuid) if "approved" in x["text"]]

    wait_for(got, desc="the message arrived", timeout=60)
    assert got() == ["[from unknown-agent] approved"], (tmp_path / "out").read_text()
    rows = [json.loads(x) for x in iso.bus_lines()]
    assert [r["from"] for r in rows if r.get("text") == "approved"] == ["unknown-agent"]
