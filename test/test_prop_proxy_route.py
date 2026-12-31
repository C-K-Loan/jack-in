"""Bug-class properties: a proxy address from a setting never widens a cell by itself (#1463).

`CCT_SANDBOX_LOCAL`, `CCT_SANDBOX_PROXY` and `CCT_SANDBOX_FETCH_ADDR` are settings any agent
of the user can edit, and their value ends up in a script the operator runs with sudo, in the
cell's config and on its egress allowlist. Before #1463 the value went there as it was: a second
address, a wildcard or shell text rode along, and the script itself ran the `set-net` line that
approved it. The class is "text from an agent-writable setting inside something the human
approves", so the value is generated (shell text, separators, wildcards, more than one address,
odd ports) and so is the allowlist the human stored.

The real `sandboxmodel.route`, `allow`, `check_route`, `config_json` and `provision_steps` run
on a temp home:

  P1  `route` gives back one plain lower-case `host:port` (one shell word, no wildcard, a port
      from 1 to 65535, stable when read again) exactly when the value is one; anything else is
      refused (rc BLOCKED)
  P2  a value that is not one address is refused by every reader of the setting; no part of it
      reaches the script, the allowlist or the config
  P3  an address the human's allowlist does not cover never gets there by the script: its
      `set-net` line is printed for the human, commented out, and the launch is refused unless
      nothing leaves the cell; an address the allowlist covers is a plain step and launches
  N7  a port written in digits that are not ASCII (`a.example:٣`) is not a
      plain `host:port` (`str.isdigit` and `int` read any Unicode digit; main refuses it now)
"""

import itertools
import re
import shlex

import pytest
from hypothesis import example, given, settings
from hypothesis import strategies as st

from cct import orgs
from cct import sandboxmodel as sm
from cct import settings as stored
from cct.config import Config
from cct.errors import EXIT_BLOCKED, CctError

BUGPROP = settings(derandomize=True, database=None, deadline=None, max_examples=300)
STATEFUL = settings(derandomize=True, database=None, deadline=None, max_examples=60)

PLAIN = re.compile(r"[A-Za-z0-9](?:[A-Za-z0-9.-]*[A-Za-z0-9])?:0*[1-9][0-9]{0,4}")
BIT = st.sampled_from(
    [
        "model.lab.example",
        ":8080",
        "192.0.2.10",
        "A.Example",
        ":",
        "443",
        "0",
        "65536",
        "65535",
        " ",
        "\n",
        "\t",
        "\u00a0",
        "*",
        "*.",
        ";",
        "$(id)",
        "`id`",
        "|",
        "&",
        ",",
        "'",
        '"',
        "\\",
        "#",
        "/",
        "@",
        "-",
        ".",
        "[::1]",
        "\x00",
        "\u00e9",
    ]
)
RAW = st.lists(BIT, min_size=1, max_size=4).map("".join)
HOST = st.sampled_from(["model.lab.example", "192.0.2.10", "Model.Lab.Example"])
PORT = st.sampled_from([8080, 443, 1, 65535])
ADDRESS = st.builds("{}:{}".format, HOST, PORT)
BEFORE = ["*.", "$(id)", "http://", "user@", "-oProxyCommand=x ", "evil.example:80 "]
AFTER = ["; touch /tmp/x #", ",evil.example:443", "\nevil.example:80", " evil.example:80", "/x"]
NOT_ONE = st.one_of(
    st.builds(str.__add__, st.sampled_from(BEFORE), ADDRESS),
    st.builds(str.__add__, ADDRESS, st.sampled_from(AFTER)),
)
# An allowlist entry written against the address under test -> does it cover that address?
ENTRIES = {
    "the address": True,
    "its parent as a wildcard": True,
    "another port": False,
    "another host": False,
    "its children as a wildcard": False,
    "the parent wildcard, another port": False,
}
MODE = st.sampled_from(["allowlist", "full", "web-vpn", "none"])

_homes = itertools.count()


@pytest.fixture(scope="module")
def home(tmp_path_factory):
    return tmp_path_factory.mktemp("proxyroute")


def _cell(home, value, mode, allow):
    """A sandbox cell (org acme, fleet f1) whose model address comes from the setting."""
    root = home / f"h{next(_homes)}"
    root.mkdir()
    cfg = Config.from_env(
        {
            "HOME": str(root),
            "PATH": "/usr/bin:/bin",
            "CCT_TEST_MODE": "1",
            "CCT_RUNNER_CONTAINER": "on",
            "CCT_TEST_CONTAINER_HOP": "/bin/false",
            "CCT_SANDBOX_LOCAL": value,
        }
    )
    orgs.add_org_file(cfg, "acme")
    stored.set_value(cfg, "fleet", "f1", "isolation", {"state": "on", "model": "local"})
    stored.set_value(cfg, "fleet", "f1", "net", {"mode": mode, "allow": allow})
    return cfg


def _entry(kind, address):
    host, port = address.lower().split(":")
    parent = "*." + host.split(".", 1)[1]
    return {
        "the address": f"{host}:{port}",
        "its parent as a wildcard": f"{parent}:{port}",
        "another port": f"{host}:{int(port) % 65535 + 1}",
        "another host": f"other.example:{port}",
        "its children as a wildcard": f"*.{host}:{port}",
        "the parent wildcard, another port": f"{parent}:{int(port) % 65535 + 1}",
    }[kind]


def _refusal(call):
    """-> the refusal `call` ends in, or None."""
    try:
        call()
    except CctError as refusal:
        return refusal
    return None


@BUGPROP
@given(st.one_of(RAW, ADDRESS, NOT_ONE))
@example("192.0.2.10:8080; touch /tmp/x #").via("#1463: shell text behind the address")
@example("192.0.2.10:8080,evil.example:443").via("#1463: a second address")
@example("*.example.com:443").via("#1463: a wildcard")
@example(" 192.0.2.10:8080").via("space around an address is not that address")
@example("Model.Lab.Example:0443")
def test_p1_route_gives_one_plain_address_or_refuses(raw):
    one = bool(PLAIN.fullmatch(raw)) and int(raw.rpartition(":")[2]) < 65536
    got = []

    refusal = _refusal(lambda: got.append(sm.route("CCT_SANDBOX_LOCAL", raw)))

    assert (refusal is None) == one, raw
    assert getattr(refusal, "exit_code", EXIT_BLOCKED) == EXIT_BLOCKED
    for address in got:
        host, _, port = raw.lower().rpartition(":")
        assert address == f"{host}:{int(port)}"  # nothing added, nothing kept but the address
        assert shlex.quote(address) == address and "*" not in address
        assert sm.route("CCT_SANDBOX_LOCAL", address) == address


@STATEFUL
@given(NOT_ONE, MODE)
@example("192.0.2.10:8080; touch /tmp/x #", "allowlist").via("#1463")
@example("192.0.2.10:8080\nevil.example:80", "none")
def test_p2_a_value_that_is_not_one_address_reaches_nothing(home, value, mode):
    cfg = _cell(home, value, mode, [])
    readers = {
        "the script": lambda: sm.provision_steps(cfg, "acme", "cct-org-acme--f1", "f1"),
        "the allowlist": lambda: sm.allow(cfg, "acme", "f1"),
        "the config": lambda: sm.config_json(cfg, "local"),
        "the launch": lambda: sm.check_route(cfg, "acme", "f1"),
    }

    refused = {name for name, call in readers.items() if "not one host:port" in str(_refusal(call))}

    # a cell nothing leaves is launched whatever the setting says; every other reader refuses
    assert refused == set(readers) - ({"the launch"} if mode == "none" else set())


@STATEFUL
@given(ADDRESS, MODE, st.lists(st.sampled_from(sorted(ENTRIES)), unique=True, max_size=3))
@example("192.0.2.10:8080", "allowlist", []).via("#1463: the script approved it itself")
@example("192.0.2.10:8080", "full", ["another port", "its children as a wildcard"])
@example("Model.Lab.Example:443", "allowlist", ["its parent as a wildcard"])
@example("192.0.2.10:8080", "none", [])
def test_p3_only_the_humans_allowlist_approves_an_address(home, address, mode, kinds):
    cfg = _cell(home, address, mode, [_entry(kind, address) for kind in kinds])
    covered = any(ENTRIES[kind] for kind in kinds)
    plain = address.lower()

    title, text = sm.provision_steps(cfg, "acme", "cct-org-acme--f1", "f1")[-1]
    launch = _refusal(lambda: sm.check_route(cfg, "acme", "f1"))

    assert plain in sm.allow(cfg, "acme", "f1")
    assert f"allow={','.join(sm.allow(cfg, 'acme', 'f1'))}" in text
    runs = [line for line in text.splitlines() if not line.startswith("# ")]
    assert (len(runs), "NOT run here" in title) == (1, False) * covered + (0, True) * (not covered)
    assert (f"{plain} comes from CCT_SANDBOX_LOCAL" in text) == (not covered)
    assert (launch is None) == (covered or mode == "none")
    said = str(launch or f"Refusing to launch: {plain}")
    assert plain in said and "Refusing to launch" in said


@BUGPROP
@given(HOST, st.sampled_from(["\u0663", "8\u0663", "\u0668\u0660", "\uff18\uff10"]))
@example("192.0.2.10", "\u0668\u0660")
def test_n7_a_port_in_other_digits_is_not_a_plain_address(host, port):
    assert _refusal(lambda: sm.route("CCT_SANDBOX_LOCAL", f"{host}:{port}")) is not None
