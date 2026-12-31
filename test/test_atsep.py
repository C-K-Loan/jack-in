"""AT-SEP section — '@' as a host-separator alias (TEST_SPEC §39).

`<host>:<name>` has always been the remote address; `@` now works too, in
EITHER order, because the codebase already speaks both directions. RMT-11
attribution writes bus origins as `<session>@<host>` (`user@mac`) while targets
were `<host>:<session>` — cli.py's own comment calls that "the @host/host:
asymmetry". An agent reading a `from` field and addressing it back was typing
the one shape cct refused, so accepting only host-first would have missed the
point of the alias.

Which side is the host is decided by DATA: exactly one side must match a
configured host alias. Both or neither is a loud refusal — a separator that
guesses is one that eventually ssh's to the wrong machine.

WHY THE NAME CHARSET CANNOT BE RELAXED, measured on this box (tmux 3.x) rather
than assumed, because someone will eventually propose it: tmux SILENTLY
REWRITES `.` and `:` in a session name to `_` (`probe.dot` -> `probe_dot`,
`probe:colon` -> `probe_colon`). Under the 1:1 naming law that is fatal — cct
would hold a name tmux does not have, and every by-name lookup would miss. `@`
is NOT rewritten (`probe@at` survives verbatim), so its exclusion is cct's own
choice to keep addressing unambiguous, not tmux's. Different reasons, same
answer: `[a-z0-9-]` stands.
"""

import pytest

from cct import remote
from cct.errors import CctError

HOSTS = ("mac", "linux")


def cfg_with_hosts(iso, *aliases):
    iso.set_hosts(*(aliases or HOSTS))
    return iso.cfg


# ── AT-01 — both orders resolve ────────────────────────────────────────────
@pytest.mark.parametrize(
    "addr",
    [
        "mac@dev",
        "dev@mac",  # name first: the shape RMT-11 already writes (`user@mac`), the whole point
    ],
)
def test_at_01_host_first_resolves(iso, addr):
    cfg = cfg_with_hosts(iso)
    assert remote.parse_at_target(cfg, addr) == ("mac", "dev")
    assert remote.parse_addr(cfg, addr) == ("mac", "dev")


def test_at_01c_both_orders_agree_for_every_configured_host(iso):
    cfg = cfg_with_hosts(iso)
    for h in HOSTS:
        assert remote.parse_at_target(cfg, f"{h}@worker") == (h, "worker")
        assert remote.parse_at_target(cfg, f"worker@{h}") == (h, "worker")


# ── AT-02 — ambiguity refuses, loudly and by name ──────────────────────────
def test_at_02_both_sides_configured_refuses_and_names_the_canonical_form(iso):
    cfg = cfg_with_hosts(iso)
    with pytest.raises(CctError) as e:
        remote.parse_at_target(cfg, "mac@linux")
    msg = str(e.value)
    assert "ambiguous" in msg.lower()
    assert "mac:linux" in msg and "linux:mac" in msg  # the exact escape hatch
    assert "mac, linux" in msg  # what IS configured


def test_at_02b_neither_side_configured_refuses(iso):
    cfg = cfg_with_hosts(iso)
    with pytest.raises(CctError) as e:
        remote.parse_at_target(cfg, "dev@worker")
    assert "neither" in str(e.value) and "mac, linux" in str(e.value)


def test_at_02c_with_no_hosts_configured_the_refusal_says_where_to_add_them(iso):
    iso.set_hosts()
    with pytest.raises(CctError) as e:
        remote.parse_at_target(iso.cfg, "dev@mac")
    assert "none" in str(e.value) and remote.hosts_file(iso.cfg) in str(e.value)


def test_at_02d_malformed_at_addresses_refuse(iso):
    cfg = cfg_with_hosts(iso)
    for bad, why in (
        ("a@b@c", "too many '@'"),
        ("@dev", "empty left side"),
        ("mac@", "empty right side"),
        ("@", "empty left side"),
    ):
        with pytest.raises(CctError, match=why):
            remote.parse_at_target(cfg, bad)


# ── AT-03 — no near-miss matching ──────────────────────────────────────────
def test_at_03_a_near_miss_host_does_not_false_match(iso):
    # 'mac2' is one edit from 'mac'. The typo guard elsewhere in cct is helpful
    # about near names; an ADDRESS must not be — guessing here ssh's somewhere.
    cfg = cfg_with_hosts(iso)
    with pytest.raises(CctError) as e:
        remote.parse_at_target(cfg, "mac2@dev")
    assert "neither" in str(e.value)


def test_at_03b_a_session_named_like_a_host_prefix_still_resolves_the_other_side(iso):
    # The mirror of 03: 'macbook' is NOT a configured host, so 'macbook@mac'
    # resolves host=mac, name=macbook rather than tripping on the prefix.
    cfg = cfg_with_hosts(iso)
    assert remote.parse_at_target(cfg, "macbook@mac") == ("mac", "macbook")


def test_at_03c_host_matching_is_case_sensitive(iso):
    """O2, architect-ruled: exact means case-exact. A widening must go RED here.

    Session names are lowercase-only by charset and this fleet's host aliases are
    lowercase, so strict is the predictable rule — and a separator that
    case-folds is a separator that quietly accepts two spellings of a machine.

    ':' is POSITIONAL: the parse takes 'MAC' as the host without asking the list. The
    address is then checked against the hosts file like '@' is (HRT-13), case included.
    """
    cfg = cfg_with_hosts(iso, "mac")
    for variant in ("MAC@dev", "dev@MAC", "Mac@dev"):
        with pytest.raises(CctError) as e:
            remote.parse_at_target(cfg, variant)
        assert "neither" in str(e.value), variant
    assert remote.parse_at_target(cfg, "mac@dev") == ("mac", "dev")  # positive control
    assert remote.parse_target("MAC:dev") == ("MAC", "dev")  # positional
    with pytest.raises(CctError, match="not a listed host"):
        remote.parse_addr(cfg, "MAC:dev")


# ── AT-04 — ':' is untouched and stays canonical ───────────────────────────
def test_at_04_colon_stays_host_first_even_when_the_name_side_is_a_host(iso):
    # THE separation of the two spellings: ':' is POSITIONAL, so `dev:mac` is
    # host 'dev', session 'mac' — it must NOT be data-resolved like '@' is, or
    # the canonical form would stop being exact.
    cfg = cfg_with_hosts(iso)
    with pytest.raises(CctError, match="'dev' is not a listed host"):
        remote.parse_addr(cfg, "dev:mac")
    assert remote.parse_target("dev:mac") == ("dev", "mac")


def test_at_04b_colon_wins_when_a_target_carries_both(iso):
    cfg = cfg_with_hosts(iso)
    assert remote.parse_addr(cfg, "mac:dev@thing") == ("mac", "dev@thing")


def test_at_04c_a_plain_name_is_not_remote(iso):
    cfg = cfg_with_hosts(iso)
    assert remote.parse_addr(cfg, "plainname") is None
    assert remote.parse_at_target(cfg, "plainname") is None
    assert not remote.has_host_sep("plainname")
    assert remote.has_host_sep("a:b") and remote.has_host_sep("a@b")


# ── AT-05 — the name charset stands, and WHY ───────────────────────────────
def test_at_05_at_is_illegal_in_a_local_name_and_says_why(iso):
    from cct import names

    with pytest.raises(CctError) as e:
        names.validate_name("dev@mac")
    assert "'@'" in str(e.value) and "host addressing" in str(e.value)
    with pytest.raises(CctError, match=r"invalid session name 'dev\.dot'"):
        names.validate_name("dev.dot")  # RES-23 allowlist, unchanged
    with pytest.raises(CctError, match="'dev:mac' contains ':'"):
        names.validate_name("dev:mac")


@pytest.mark.integration
def test_at_05b_tmux_rewrites_dot_and_colon_but_not_at(iso):
    """The MEASUREMENT behind the charset rule, pinned so it cannot rot.

    tmux silently rewrites `.` and `:` in a session name to `_`. Under the 1:1
    naming law that is fatal: cct would hold a name tmux does not have. `@` is
    NOT rewritten, so excluding it is cct's own choice about addressing rather
    than a tmux constraint. If a future tmux changes either answer, this case
    fails and the reasoning gets re-derived instead of quietly inherited.
    """
    probes = {"dot": "probe.dot", "colon": "probe:colon", "at": "probe@at"}
    for raw in probes.values():
        iso.raw_session(raw, allow_unprefixed=True)
    live = set(iso.live_sessions())
    assert "probe_dot" in live and "probe.dot" not in live
    assert "probe_colon" in live and "probe:colon" not in live
    assert "probe@at" in live  # survives verbatim — not a tmux restriction


# ── AT-06 — the verbs actually route it (integration, ssh recorder) ────────
@pytest.mark.integration
def test_at_06_send_ships_at_addressed_targets_in_both_orders(iso):
    iso.set_hosts("mac")
    env = {"CCT_SSH": iso.ssh_recorder()}
    iso.run("send", "mac@dev", "host-first", env=env)
    iso.run("send", "dev@mac", "name-first", env=env)
    # the version handshake probes first, so select the lines carrying the verb
    lines = [" ".join(a) for a in iso.ssh_argv_lines() if "cct send" in " ".join(a)]
    assert len(lines) == 2
    for line, body in zip(lines, ("host-first", "name-first"), strict=True):
        # the HOST is the ssh destination, both ways
        assert " mac " in line and " cct send " in line
        assert "dev" in line and body in line


@pytest.mark.integration
def test_at_06b_peek_and_kill_route_at_targets_too(iso):
    iso.set_hosts("mac")
    env = {"CCT_SSH": iso.ssh_recorder()}
    iso.run("peek", "dev@mac", env=env)
    iso.run("kill", "mac@dev", env=env)
    lines = [" ".join(a) for a in iso.ssh_argv_lines()]
    peeks = [x for x in lines if "cct peek" in x]
    kills = [x for x in lines if "cct kill" in x]
    assert len(peeks) == 1 and " mac CCT_ROUTED=1 cct peek " in peeks[0] and "dev" in peeks[0]
    assert len(kills) == 1 and " mac CCT_ROUTED=1 cct kill " in kills[0] and "dev" in kills[0]


def test_at_06_spawn_attach_routes_at_targets_in_both_orders(iso, monkeypatch):
    """O3: the spawn/attach verb, which AT-01 claims and the ssh-recorder cases
    cannot reach — remote.attach execvp's in prod, so it is stubbed to record."""
    from cct import cli
    from cct import remote as remote_mod

    class _Exec(Exception):
        """Stand-in for execvp 'never returns' so the test regains control."""

    iso.set_hosts("mac")
    rec = []

    def fake_attach(cfg, host, name):
        rec.append((host, name))
        raise _Exec

    monkeypatch.setattr(remote_mod, "attach", fake_attach)
    for target in ("mac@dev", "dev@mac"):
        with pytest.raises(_Exec):
            cli.cmd_spawn(iso.cfg, [target])
    assert rec == [("mac", "dev"), ("mac", "dev")]  # both orders, same session


@pytest.mark.integration
def test_at_06c_a_refused_at_address_never_reaches_ssh(iso):
    # RMT-08's discipline, inherited: a rejected address must not have exec'd
    # ssh. A refusal that already opened a connection is not a refusal.
    iso.set_hosts("mac", "linux")
    env = {"CCT_SSH": iso.ssh_recorder()}
    for bad in ("mac@linux", "dev@worker", "a@b@c"):
        r = iso.run("send", bad, "msg", env=env)
        assert r.returncode != 0, bad
    assert iso.ssh_argv_lines() == []


@pytest.mark.integration
def test_at_06d_a_local_name_with_an_at_is_still_refused_locally(iso):
    # No host separator semantics can make '@' legal in a LOCAL name: with no
    # hosts configured the address refuses rather than falling through to a
    # local session lookup that would slug it.
    iso.set_hosts()
    r = iso.run("send", "dev@mac", "msg")
    assert r.returncode != 0 and "@" in r.stderr


def test_at_06e_an_internal_caller_handing_send_an_at_address_is_refused(iso):
    """The local send path refuses '@' the way it refuses ':' — and at rc 1, not rc 3.

    cmd_send routes a remote-addressed target to ssh before messaging.send ever
    runs, so this arm is only reachable by an INTERNAL caller — broadcast today,
    something written later. The refusal is not what would otherwise be silent:
    `validate_name`'s allowlist already rejects '@' a few lines down. What this
    arm buys is a LOUD EARLY refusal with an ADDRESSING-shaped message, before
    any send machinery runs, instead of a generic "invalid send target" naming
    a regex — the caller learns it handed over an address, not a bad name.

    THE EXIT CODE IS THE POINT (O1): rc 3 is the RETRYABLE code, and a remote
    address on the local transport is permanently invalid. Returning 3 would
    tell every rc-gated retry loop to hammer it forever, so both this arm and
    the ':' arm exit USAGE.
    """
    from cct import messaging
    from cct.errors import EXIT_USAGE
    from cct.resolve import World

    cfg = iso.cfg
    cfg.ensure_dirs()
    before = len(iso.bus_lines())
    with pytest.raises(CctError) as e:
        messaging.send(cfg, World(cfg), "dev@mac", "internal caller")
    assert "remote address" in str(e.value) and "'@'" in str(e.value)
    assert e.value.exit_code == EXIT_USAGE  # NOT EXIT_FAILED: never retryable
    assert len(iso.bus_lines()) == before  # refused BEFORE any bus write


def test_at_06f_the_colon_arm_is_not_retryable_either(iso):
    """O1's other half: the ':' arm had the same rc-3 defect and is fixed with it.

    Pinned separately from the '@' arm so a future change to one cannot silently
    regress the other — they are two call sites of the same rule, not one.
    """
    from cct import messaging
    from cct.errors import EXIT_USAGE
    from cct.resolve import World

    cfg = iso.cfg
    cfg.ensure_dirs()
    for bad in ("somehost:agent", "host:", "a:b:c"):
        with pytest.raises(CctError) as e:
            messaging.send(cfg, World(cfg), bad, "internal caller")
        assert e.value.exit_code == EXIT_USAGE, bad
