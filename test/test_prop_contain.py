"""Containment decisions as properties (Fable lane 4, implicit invariants; theme 1).

Three rules the cell code relies on and states nowhere as a checked fact. Each holds for every
generated input; the list of invariants, and the counterexamples found beside these proofs, is
reviews/FABLE-INVARIANTS-2026-12-23.md.

  C1  `containerrunner.run_argv` either refuses or returns a `podman run` that has no network,
      drops every capability, forbids new privileges, mounts only the three folders it was
      given, and consists of known flags only (no input can add a flag or a positional).
  C2  the isolation gate judges a write at the scope it is written to. When it sees nothing
      loosened there, no narrower scope (a fleet of the org, an agent of the fleet) is loosened
      in any FIELD either. (The CELL a fleet runs in is not a field: see counterexample X3.)
  C3  an egress write the gate lets an agent make never widens what can leave the cell, and
      neither does any chain of such writes (`none` passes nothing, whatever its list says).
"""

import proptest_gens  # noqa: F401  (registers and loads the gate / deep profile)
import pytest
from hypothesis import example, given
from hypothesis import strategies as st

from cct import containerrunner as cr
from cct import isolation
from cct.config import Config
from cct.errors import CctError

# -- C1 -------------------------------------------------------------------------------------------
FLAGS = {
    "--detach", "--init", "--name", "--read-only", "--cap-drop", "--cap-add", "--security-opt",
    "--network", "--userns", "--label", "--tmpfs", "--volume", "--env", "--device", "--memory",
    "--memory-swap", "--pids-limit", "--cpus",
}  # fmt: skip
PATH = st.one_of(
    st.from_regex(r"/[A-Za-z0-9._-]{1,8}(/[A-Za-z0-9._-]{1,8}){0,2}", fullmatch=True),
    st.text(max_size=12),  # hostile: spaces, colons, commas, leading dashes, newlines
    st.sampled_from(["/a/../etc", "/a:/etc:rw", "--privileged", "/a,z", ""]),
)
ARGS = st.fixed_dictionaries(
    {
        "user": st.text(min_size=1, max_size=10),
        "orgdir": PATH,
        "userhome": PATH,
        "sockdir": PATH,
        "seccomp": st.one_of(st.just(""), PATH),
        "model_fwd": st.sampled_from(
            ["", "127.0.0.1:4141", "0.0.0.0:80", "127.0.0.1:1 --net=host"]
        ),
        "root": st.booleans(),
        "tools": st.lists(st.sampled_from([*isolation.CATALOG, "rm -rf"]), max_size=2, unique=True),
        "devices": st.lists(PATH, max_size=2),
        "transmit": st.sampled_from(["", *cr.TRANSMIT, "all"]),
        "limits": st.dictionaries(
            st.sampled_from(["mem_max", "pids", "cpu_quota"]), st.integers(1, 10**9), max_size=3
        ),
    }
)
GOOD = {
    "user": "cct-org-acme", "orgdir": "/srv/o", "userhome": "/srv/h", "sockdir": "/srv/s",
    "seccomp": "/srv/p.json", "model_fwd": "127.0.0.1:4141", "root": False, "tools": [],
    "devices": ["/dev/ttyACM0"], "transmit": "filtered", "limits": {"mem_max": 1, "pids": 2},
}  # fmt: skip


@given(ARGS)
@example(GOOD)
@example({**GOOD, "root": True, "seccomp": "", "devices": []})
@example({**GOOD, "orgdir": "/a:/etc:rw"})
def test_c1_a_container_never_has_network_caps_or_a_mount_it_was_not_given(a):
    try:
        argv = cr.run_argv(**a)
    except CctError:
        return  # a refusal launches nothing
    assert argv[:2] == ["podman", "run"] and argv[-1] == cr.IMAGE
    body = argv[2:-1]
    assert {x.partition("=")[0] for x in body} <= FLAGS  # no input became a flag or a positional
    assert [x for x in body if x.startswith("--network")] == ["--network=none"]
    assert "--cap-drop=all" in body and "--security-opt=no-new-privileges" in body
    assert [x for x in body if x.startswith("--cap-add")] == [f"--cap-add={cr.ROOT_CAPS}"] * a[
        "root"
    ]
    assert ("--read-only" in body) != a["root"] and ("--userns=keep-id" in body) != a["root"]
    vols = [x[len("--volume=") :].split(":") for x in body if x.startswith("--volume=")]
    assert [v[0] for v in vols] == [a["orgdir"], a["userhome"] + "/state", a["sockdir"]]
    assert vols[2][-1] == "ro" and all("exec" not in v[-1] for v in vols)
    devs = [x for x in body if x.startswith("--device=")]
    assert devs == [f"--device={n}:/dev/cct/dev{i}" for i, n in enumerate(a["devices"])]


# -- C2 -------------------------------------------------------------------------------------------
HOSTS = ["a.example:443", "b.example:443", "c.example:80"]
SHARED = {  # fields any level may carry
    "state": st.sampled_from(isolation.STATES),
    "model": st.sampled_from(isolation.MODELS),
    "fetch": st.booleans(),
    "allow": st.lists(st.sampled_from(HOSTS), min_size=1, max_size=3, unique=True),
    "project": st.sampled_from(["web", "api"]),
}
WIDE = {  # the cell-wide knobs: never on an agent row (the command refuses them there)
    "root": st.booleans(),
    "tools": st.lists(st.sampled_from(isolation.CATALOG), max_size=2, unique=True),
    **{k: st.integers(1, 3) for k in isolation.LIMIT_DEFAULTS},
}
K = isolation.SETTING_KEY
SLOTS = {  # every row of one org with two fleets and one named agent in each
    ("org", "acme", K): {**SHARED, **WIDE},
    ("fleet", "f1", K): {**SHARED, **WIDE},
    ("fleet", "f2", K): {**SHARED, **WIDE},
    ("fleet", "f1", isolation.agent_key("a1")): SHARED,
    ("fleet", "f2", isolation.agent_key("a1")): SHARED,
}
STORE = st.fixed_dictionaries(
    {}, optional={k: st.fixed_dictionaries({}, optional=v) for k, v in SLOTS.items()}
)
WRITE = st.sampled_from(sorted(SLOTS)).flatmap(
    lambda slot: st.tuples(
        st.just(slot),
        st.sampled_from(["", "on", "off", "clear"]),
        st.fixed_dictionaries(
            {}, optional={k: st.none() | v for k, v in SLOTS[slot].items() if k != "state"}
        ),
    )
)
SCOPE_OF = {  # slot -> (fleet, agent) the gate resolves, and every narrower observer
    ("org", "acme", K): [
        ("", ""),
        ("f1", ""),
        ("f2", ""),
        ("f1", "a1"),
        ("f2", "a1"),
        ("f1", "zz"),
    ],
    ("fleet", "f1", K): [("f1", ""), ("f1", "a1"), ("f1", "zz")],
    ("fleet", "f2", K): [("f2", ""), ("f2", "a1")],
    ("fleet", "f1", isolation.agent_key("a1")): [("f1", "a1")],
    ("fleet", "f2", isolation.agent_key("a1")): [("f2", "a1")],
}


@pytest.fixture(scope="module")
def cfg(tmp_path_factory):
    home = tmp_path_factory.mktemp("contain")
    return Config.from_env(
        {"HOME": str(home), "CCT_DIR": str(home / "cct"), "CCT_ROOT": str(home / "root")}
    )


def _written(store, slot, word, upd):
    """The row `isolation.command` stores for `[on|off|clear] k=v ...` (its five lines)."""
    if word == "clear":
        return {}
    new = {**store.get(slot, {}), **upd}
    new = {k: v for k, v in new.items() if v is not None}
    return {**new, **({"state": word} if word else {})}


@given(STORE, WRITE)
@example({("org", "acme", K): {"allow": ["a.example:443"]}}, (("org", "acme", K), "clear", {}))
@example({}, (("fleet", "f1", K), "", {"root": True}))
def test_c2_a_write_the_gate_passes_loosens_no_field_of_any_narrower_scope(cfg, store, write):
    slot, word, upd = write
    after = {**store, slot: _written(store, slot, word, upd)}
    seen = [
        isolation.loosens(
            isolation.resolve(cfg, store, "acme", f, a), isolation.resolve(cfg, after, "acme", f, a)
        )
        for f, a in SCOPE_OF[slot]
    ]
    assert seen[0] or not any(seen[1:]), (
        slot,
        word,
        upd,
        seen,
    )  # gated at the scope, or nobody loosens


# -- C3 -------------------------------------------------------------------------------------------
NET = st.fixed_dictionaries(
    {
        "mode": st.sampled_from(sorted(isolation.NET_RANK)),
        "allow": st.lists(st.sampled_from(HOSTS), max_size=3, unique=True),
        "ports": st.lists(st.sampled_from([80, 443, 8443]), max_size=2, unique=True),
    }
)


def _passes(row):
    """What a row lets out, as a comparable triple: `none` passes nothing whatever it lists."""
    if row["mode"] == "none":
        return (0, frozenset(), frozenset())
    return (isolation.NET_RANK[row["mode"]], frozenset(row["allow"]), frozenset(row["ports"]))


def _within(new, old):
    return new[0] <= old[0] and new[1] <= old[1] and new[2] <= old[2]


@given(NET, st.lists(NET, min_size=1, max_size=4))
@example(
    {"mode": "allowlist", "allow": HOSTS[:1], "ports": []},
    [{"mode": "none", "allow": HOSTS, "ports": [80]}],
)
def test_c3_no_chain_of_ungated_egress_writes_lets_more_out_than_the_start(start, writes):
    row = start
    for new in writes:
        row = (
            new if not isolation.net_loosens(row, new) else row
        )  # a gated write: the agent is refused
        assert _within(_passes(row), _passes(start)), (start, writes)
