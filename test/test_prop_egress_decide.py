"""Bug-class properties: the egress broker never dials an address that is not public (#1389).

A cell's only way out is the broker, and `egressbroker.decide` picks which of a name's resolved
addresses it may connect to. Before #1389 "public" was Python's `is_global`, which lets through
ranges that are not the internet (the 6to4 relay block, on some Python versions more), and an
IPv4-mapped IPv6 form of an address was unwrapped and judged as that address.

The real `decide` runs here over a generated setting (mode, allow entries), a generated target
(a listed or unlisted name, an address literal the human wrote or did not) and generated DNS
answers built from numbers: public IPv4, every special IPv4 block, and IPv6 in several forms.
Whether an address is public is known from how it was built, not asked of the product:

  G1  every address handed back is a public IPv4, or the very literal the human put on the list
      with that port; no IPv6 form and no special block ever comes back
  G2  what comes back is the allowed part of what was resolved, in order, nothing invented, and
      a reason is given exactly when nothing comes back
  G3  mode `none`, an unknown mode and an allowlist that does not list host:port open nothing
  G4  in `full` mode the host's own home address is never dialled, and a home setting that
      cannot be read refuses everything
"""

import ipaddress

from hypothesis import example, given, settings
from hypothesis import strategies as st

from cct import egressbroker

BUGPROP = settings(derandomize=True, database=None, deadline=None, max_examples=300)

# (first three octets, prefix length): built from numbers so no address literal is written here.
SPECIAL_BLOCKS = [
    ((0, 0, 0), 8),
    ((10, 0, 0), 8),
    ((100, 64, 0), 10),
    ((127, 0, 0), 8),
    ((169, 254, 0), 16),
    ((172, 16, 0), 12),
    ((192, 0, 0), 24),
    ((192, 0, 2), 24),
    ((192, 88, 99), 24),
    ((192, 168, 0), 16),
    ((198, 18, 0), 15),
    ((198, 51, 100), 24),
    ((203, 0, 113), 24),
    ((224, 0, 0), 4),
    ((240, 0, 0), 4),
]
PUBLIC_BLOCKS = [((1, 1, 1), 24), ((8, 8, 8), 24), ((93, 184, 216), 24), ((151, 101, 0), 16)]


def _v4(block, offset):
    (a, b, c), prefix = block
    base = (a << 24) | (b << 16) | (c << 8)
    return str(ipaddress.IPv4Address(base + offset % (1 << (32 - prefix))))


OFFSET = st.integers(0, (1 << 24) - 1)
PUBLIC_V4 = st.builds(_v4, st.sampled_from(PUBLIC_BLOCKS), OFFSET)
SPECIAL_V4 = st.builds(_v4, st.sampled_from(SPECIAL_BLOCKS), OFFSET)
V6 = st.one_of(
    st.one_of(PUBLIC_V4, SPECIAL_V4).map(lambda v4: f"::ffff:{v4}"),  # IPv4-mapped
    st.one_of(PUBLIC_V4, SPECIAL_V4).map(lambda v4: str(ipaddress.IPv6Address(f"2002::{v4}"))),
    st.integers(0, (1 << 64) - 1).map(lambda n: str(ipaddress.IPv6Address((0x2606 << 112) + n))),
    st.sampled_from(["::1", "::", "fe80::1", "fc00::1"]),
)
JUNK = st.sampled_from(["", "not-an-address", "1.2.3", "localhost"])
ANSWER = st.one_of(PUBLIC_V4, PUBLIC_V4, PUBLIC_V4, SPECIAL_V4, SPECIAL_V4, V6, JUNK)
ANSWERS = st.lists(ANSWER, min_size=1, max_size=5)

NAMES = ["api.example.com", "cdn.example.org", "deep.cdn.example.org", "example.org", "other.test"]
PORT = st.sampled_from([443, 80, 8443])
ENTRY = st.one_of(
    st.tuples(st.sampled_from([*NAMES, "*.example.org"]), PORT),
    st.tuples(st.one_of(PUBLIC_V4, SPECIAL_V4), PORT),
).map(lambda hp: f"{hp[0]}:{hp[1]}")
MODE = st.sampled_from(["full", "full", "allowlist", "allowlist", "none", "everything"])
SPELLING = st.sampled_from([str, str.upper, lambda h: h + "."])


def _is_ip(text):
    try:
        ipaddress.ip_address(text)
    except ValueError:
        return False
    return True


@st.composite
def cases(draw):
    """A setting, a target and its DNS answers; the target is often one the setting names."""
    allow = draw(st.lists(ENTRY, max_size=3))
    answers = draw(ANSWERS)
    port = draw(PORT)
    host = draw(st.sampled_from([*NAMES, "x.cdn.example.org", *answers[:2]]))
    nameable = host in NAMES or (":" not in host and _is_ip(host))
    allow += [f"{host}:{port}"] * (nameable and draw(st.booleans()))
    first = answers[0]
    return {
        "mode": draw(MODE),
        "allow": allow,
        "host": host,
        "typed": draw(SPELLING)(host),
        "port": port,
        "answers": [host, *answers] if draw(st.booleans()) else answers,
        "home": draw(
            st.sampled_from(["", "", "", first, f"{first}, {answers[-1]}", "unreadable", " , "])
        ),
    }


def _is_public(addr):
    """Public by construction: a dotted quad inside one of the PUBLIC_BLOCKS."""
    parts = addr.split(".")
    return (
        len(parts) == 4
        and all(p.isdigit() for p in parts)
        and any(
            tuple(map(int, parts[: prefix // 8])) == block[: prefix // 8]
            for block, prefix in PUBLIC_BLOCKS
        )
    )


def _listed(case):
    """Did the human put this host and port on the allowlist (a wildcard covers subdomains)?"""
    host, port = case["host"], case["port"]
    for entry in case["allow"]:
        name, _colon, entry_port = entry.rpartition(":")
        covers = host.endswith(name[1:]) if name.startswith("*.") else name == host
        if covers and int(entry_port) == port:
            return True
    return False


def _home(case):
    """(the home addresses, readable) of a `full` setting; other modes have none."""
    items = [p.strip() for p in case["home"].split(",") if p.strip()]
    if case["mode"] != "full" or not case["home"].strip():
        return set(), True
    readable = bool(items) and all(_is_ip(p) for p in items)
    return set(items) if readable else set(), readable


def _expected(case):
    mode, host = case["mode"], case["host"]
    wrote_literal = f"{host}:{case['port']}" in case["allow"] and _is_ip(host)
    home, readable = _home(case)
    shut = (
        mode not in ("allowlist", "full")
        or (mode == "allowlist" and not _listed(case))
        or not readable
    )
    return [
        a
        for a in case["answers"]
        if not shut and ((_is_public(a) and a not in home) or (wrote_literal and a == host))
    ]


@BUGPROP
@given(cases())
@example(
    {
        "mode": "full",
        "allow": [],
        "host": "api.example.com",
        "typed": "api.example.com",
        "port": 443,
        "answers": [_v4(((192, 88, 99), 24), 1), f"::ffff:{_v4(((8, 8, 8), 24), 8)}"],
        "home": "",
    }
).via("#1389: the 6to4 relay block and an IPv4-mapped form are not the internet")
@example(
    {
        "mode": "full",
        "allow": [f"{_v4(((127, 0, 0), 8), 1)}:8443"],
        "host": _v4(((127, 0, 0), 8), 1),
        "typed": _v4(((127, 0, 0), 8), 1),
        "port": 8443,
        "answers": [_v4(((127, 0, 0), 8), 1)],
        "home": "",
    }
).via("the one way a special address is dialled: the human wrote that literal and port")
@example(
    {
        "mode": "full",
        "allow": [],
        "host": "api.example.com",
        "typed": "API.EXAMPLE.COM.",
        "port": 443,
        "answers": [_v4(((1, 1, 1), 24), 1), _v4(((8, 8, 8), 24), 8)],
        "home": _v4(((1, 1, 1), 24), 1),
    }
).via("G4: the home address is left out, the other answer stays")
def test_g1_to_g4_only_public_addresses_or_the_literal_the_human_wrote(case):
    setting = {"mode": case["mode"], "allow": case["allow"]}

    ok, why = egressbroker.decide(
        setting, case["typed"], case["port"], case["answers"], case["home"]
    )

    assert ok == _expected(case)  # G2, G3, G4: the allowed part, in order, nothing invented
    assert bool(why) == (not ok)  # G2: a reason exactly when nothing is dialled
    for addr in ok:  # G1, stated on its own: never IPv6, never a special block by accident
        literal = addr == case["host"] and f"{addr}:{case['port']}" in case["allow"]
        assert ":" not in addr and (_is_public(addr) or literal)
