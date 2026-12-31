"""Bug-class properties: one name, two readers (the egress NUL name, egress sweep 12-26 bug 1).

A cell asks the egress broker for `CONNECT <name>:<port>`. The broker matches the name against
the human's allowlist as a Python string and then hands it to the lookup, which is C code: there
a name ENDS at a NUL byte. `<any host>\\0.allowed.example` is a subdomain of `*.allowed.example`
to the match and `<any host>` to the lookup, so one wildcard entry opened every public host on
its port. The class is wider than the one byte: whenever a name holds something a second reader
may read differently (a control byte, a slash, an `@`, a `%`, non-ASCII text), the list has
approved a text and not a host.

The rule: a name is matched, looked up and dialled only when it is a plain host name, which is
dot-separated labels of ASCII letters, digits and inner hyphens (case and one trailing dot aside).
Every reader agrees about such a name. `_plain` below is that rule written from the definition,
not taken from the product.

  W1  web-vpn (`vpnrules.vet`): a name that is not plain gets no address, whatever the resolver
      answers; a plain public name gets the resolver's public answer
  D1  allowlist and full mode (`egressbroker.decide`): the same, for any setting that would let
      the plain form of the name through
  D2  the real broker on a unix socket (resolver and upstream are fakes, no network): a CONNECT
      for a name that is not plain is refused, nothing is dialled, and no such name reaches the
      lookup; a listed plain name is connected

W1 holds on main (web-vpn always judged the name's labels). D1 and D2 were the bug (egress sweep
12-26, bug 1); the egress fix is on main and they hold, so they are plain tests.
"""

import contextlib
import itertools
import re
import socket
import tempfile
import threading

import pytest
from hypothesis import example, given, settings
from hypothesis import strategies as st

from cct import egressbroker, isolation, orgs, vpnrules
from cct.config import Config

BUGPROP = settings(derandomize=True, database=None, deadline=None, max_examples=200)
E2E = settings(derandomize=True, database=None, deadline=None, max_examples=60)

SUFFIX = "allowed.example"
EXACT = "api.listed.example"
ALLOW = [f"*.{SUFFIX}:443", f"{EXACT}:443"]
PUBLIC = ".".join(map(str, (93, 184, 216, 34)))  # built from numbers: no address literal here
OTHER = ".".join(map(str, (151, 101, 1, 9)))
HOME, EXIT = ".".join(map(str, (198, 51, 100, 7))), ".".join(map(str, (203, 0, 113, 9)))

# What a second reader may take differently. NUL first: the gate profile draws the first most.
# No white space: the request line is split on it, and `vpnrules.norm_host` trims it.
FOREIGN = ["\x00", "\x01", "\x1b", "\x7f", "/", "@", "%", "\\", "\xe9", "\xff"]
_LABEL = re.compile(r"[a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?")
WORD = st.text("abcxyz019", min_size=1, max_size=6)


def _plain(raw):
    """The rule: ASCII, and after case and one trailing dot, every label is a host-name label."""
    name = raw.lower().removesuffix(".")
    return raw.isascii() and all(_LABEL.fullmatch(label) for label in name.split("."))


@st.composite
def plain_names(draw):
    """A name the allowlist covers: the exact entry or a subdomain of the wildcard, any case."""
    name = draw(st.sampled_from([f"{draw(WORD)}.{SUFFIX}", EXACT, f"a.{draw(WORD)}.{SUFFIX}"]))
    name = name.upper() if draw(st.booleans()) else name
    return name + ("." if draw(st.booleans()) else "")


@st.composite
def odd_names(draw):
    """A name the allowlist's string match may take, holding one thing a lookup reads otherwise."""
    x = draw(st.sampled_from(FOREIGN))
    front = draw(st.sampled_from([OTHER, "evil.example", draw(WORD)]))
    listed = draw(plain_names())
    cut = draw(st.integers(0, len(listed)))
    return draw(st.sampled_from([f"{front}{x}.{SUFFIX}", listed[:cut] + x + listed[cut:]]))


def test_the_generators_keep_their_promise():
    """`_plain` says yes to every listed form and no to every foreign character, at any place."""
    assert all(_plain(n) for n in (EXACT, EXACT.upper() + ".", f"a-b.{SUFFIX}", PUBLIC))
    for x in FOREIGN:
        odd = (x + EXACT, EXACT + x, f"a{x}b.{SUFFIX}", f"{x}.{SUFFIX}")
        assert not any(_plain(n) for n in odd)
    assert not _plain("\u212a.example") and not _plain(f"-a.{SUFFIX}") and not _plain("a..b")


@BUGPROP
@given(st.one_of(odd_names(), plain_names()))
@example(f"{OTHER}\x00.{SUFFIX}")
@example(EXACT)
def test_w1_web_vpn_gives_a_name_that_is_not_plain_no_address(name):
    got, why = vpnrules.vet(
        name, 443, lambda host: [PUBLIC], ports=[443], home_ips=[HOME], exit_ips=[EXIT]
    )
    assert (got, why == "") == (([PUBLIC], True) if _plain(name) else ([], False)), (name, why)


@BUGPROP
@given(
    st.one_of(odd_names(), plain_names()),
    st.sampled_from([{"mode": "allowlist", "allow": ALLOW}, {"mode": "full"}]),
)
@example(f"{OTHER}\x00.{SUFFIX}", {"mode": "allowlist", "allow": ALLOW})
@example(f"evil.example\x00.{SUFFIX}", {"mode": "full"})
@example(EXACT, {"mode": "allowlist", "allow": ALLOW})
@example(f"\u212a.{SUFFIX}", {"mode": "allowlist", "allow": ALLOW})  # lower-cases to `k`
def test_d1_the_list_lets_only_a_plain_name_through(name, setting):
    got, why = egressbroker.decide(setting, name, 443, [PUBLIC])
    assert (got, why == "") == (([PUBLIC], True) if _plain(name) else ([], False)), (name, why)


class _Rig:
    """The real broker on a unix socket, with a resolver and an upstream that only record."""

    def __init__(self, folder):
        self.cfg = Config.from_env({"HOME": folder, "PATH": "/usr/bin:/bin", "CCT_TEST_MODE": "1"})
        orgs.add_org_file(self.cfg, "acme")
        self.looked_up, self.dialled, self.far_ends = [], [], []
        self.path = f"{folder}/b.sock"
        self.srv = egressbroker.Broker(self.path, self.cfg, "acme", self._resolve, self._connect)
        tick = itertools.count(1)  # an hour a call: the per-minute rate limits never refuse a case
        self.srv.limits.clock = lambda: next(tick) * 3600.0
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()

    def _resolve(self, host, port):
        self.looked_up.append(host)
        return [PUBLIC]

    def _connect(self, addr, port):
        self.dialled.append((addr, port))
        near, far = socket.socketpair()
        self.far_ends.append(far)
        return near

    def ask(self, name):
        """Status code of `CONNECT name:443`; the tunnel, if one opened, is closed again."""
        del self.looked_up[:], self.dialled[:]
        with socket.socket(socket.AF_UNIX) as c:
            c.settimeout(30)
            c.connect(self.path)
            c.sendall(b"CONNECT " + name.encode("latin-1") + b":443 HTTP/1.1\r\n\r\n")
            head = c.recv(200)
            for far in self.far_ends:
                far.close()  # the upstream hangs up, so the broker ends the tunnel
            del self.far_ends[:]
            with contextlib.suppress(OSError):
                c.makefile("rb").read()  # until the broker has closed its side
        return int(head.split()[1])


@pytest.fixture(scope="module")
def rig():
    with tempfile.TemporaryDirectory(prefix="egn-") as folder:
        r = _Rig(folder)
        not_human = isolation._not_human
        isolation._not_human = lambda cfg, *a, **k: ""  # set-net is a human-only verb (conftest)
        try:
            allow = "allow=" + ",".join(ALLOW)
            assert egressbroker.command(r.cfg, "set-net", ["acme", "allowlist", allow], False) == 0
        finally:
            isolation._not_human = not_human
        try:
            yield r
        finally:
            r.srv.shutdown()
            r.srv.server_close()


def test_d2_the_broker_dials_for_a_plain_listed_name_only(rig):
    @E2E
    @given(st.one_of(odd_names(), plain_names()))
    @example(f"{OTHER}\x00.{SUFFIX}")
    @example(f"a.{SUFFIX}")
    def run(name):
        got = (rig.ask(name) == 200, rig.dialled, all(_plain(seen) for seen in rig.looked_up))
        assert got == ((True, [(PUBLIC, 443)], True) if _plain(name) else (False, [], True)), name

    run()
