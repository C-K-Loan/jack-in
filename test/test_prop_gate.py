"""The human gate against what a cell can REALLY reach, over generated stores.

G1  a set-isolation write after which any fleet or agent reaches a folder or a host it did not
    reach before is a loosening, and the reasons name the fleet when its cell changed. What a
    view reaches is computed here from the resolved cell and the broker's own `decide`, not
    from the reasons.
G2  over any chain of set-net commands by agents and the human: a host is stored only after the
    human approved a reason naming it, and a write that puts hosts in force names each of them.
"""

import json
import os

import proptest_gens  # noqa: F401  (registers and loads the gate / deep profile)
import pytest
from hypothesis import example, given
from hypothesis import strategies as st

from cct import containerrunner, isolation, orgs, settings
from cct import egressbroker as eb
from cct.config import Config
from cct.errors import CctError

K = isolation.SETTING_KEY
A1 = isolation.agent_key("a1")
HOSTS = ["a.example:443", "b.example:443", "192.0.2.5:22"]  # two public names, one private literal
ADDRS = {"a.example": ["93.184.216.34"], "b.example": ["93.184.216.35"], "192.0.2.5": ["192.0.2.5"]}
FOLDERS = frozenset({"f1", "f2", "web", "secrets"})  # what lies under the org folder

ROW = st.fixed_dictionaries(
    {},
    optional={
        "state": st.sampled_from(isolation.STATES),
        "project": st.just("web"),
        "fetch": st.booleans(),
    },
)
NET = st.fixed_dictionaries(
    {
        "mode": st.sampled_from(sorted(isolation.NET_RANK)),
        "allow": st.lists(st.sampled_from(HOSTS), max_size=3, unique=True),
    }
)
RUNNER = st.sampled_from([{}, {"kind": "scope"}, {"kind": "container"}])
SLOTS = [("org", "acme", K), ("fleet", "f1", K), ("fleet", "f2", K), ("fleet", "f1", A1)]
SCOPES = [("org", "acme"), ("fleet", "f1"), ("fleet", "f2")]
STORE = st.fixed_dictionaries({}, optional=dict.fromkeys(SLOTS, ROW))
NETS = st.fixed_dictionaries({}, optional=dict.fromkeys(SCOPES, NET))
RUNNERS = st.fixed_dictionaries({}, optional=dict.fromkeys(SCOPES, RUNNER))
VIEWS = [("", ""), ("f1", ""), ("f1", "a1"), ("f2", "")]
ON = {"state": "on"}


@pytest.fixture(scope="module")
def cfg(tmp_path_factory):
    home = tmp_path_factory.mktemp("gate")
    c = Config.from_env({"HOME": str(home), "PATH": "/usr/bin:/bin", "CCT_TEST_MODE": "1"})
    orgs.add_org_file(c, "acme")
    for f in ("f1", "f2"):
        orgs.add_fleet(c, "acme", f)
    return c


def in_force(net):
    """The routes a net row opens: (how, host:port), by the broker's own decision."""
    if net["mode"] == "web-vpn":  # any public host on 443, by the VPN exit, whatever the list says
        return {("vpn", h) for h in HOSTS[:2]}
    split = [(h, *h.rsplit(":", 1)) for h in HOSTS]
    return {
        ("direct", h) for h, name, port in split if eb.decide(net, name, int(port), ADDRS[name])[0]
    }


def reach(cfg, store, fleet, agent):
    """(cell, folders, routes) of one view; None on the host, where nothing is held back."""
    eff = isolation.resolve(cfg, store, "acme", fleet, agent)
    if eff["state"] != "on" and containerrunner.row_kind(cfg, "acme", fleet) != "container":
        return None
    own = "/" in eff["cell"]
    folders = {eff["project"] or fleet} if own else FOLDERS
    return eff["cell"], folders, in_force(eb.effective(cfg, "acme", fleet if own else ""))


def grows(old, new):
    return old is not None and (new is None or not (new[1] <= old[1] and new[2] <= old[2]))


@given(STORE, NETS, RUNNERS, st.sampled_from(SLOTS), ROW)
@example({SLOTS[1]: ON}, {}, {}, SLOTS[0], ON)  # own cell -> the whole-org cell
@example({SLOTS[1]: ON}, {}, {}, SLOTS[3], {"state": "off"})  # an agent row opens nothing
@example(  # in the org's box by its runner row -> its own cell, whose egress is wider
    {}, {SCOPES[1]: {"mode": "full", "allow": []}}, {SCOPES[0]: {"kind": "container"}}, SLOTS[1], ON
)
@example({SLOTS[0]: ON}, {}, {}, SLOTS[0], {})  # the box goes away
@example(  # its own cell goes away and its runner row leaves it in the org's
    {SLOTS[1]: ON}, {}, {SCOPES[0]: {"kind": "container"}}, SLOTS[1], {}
)
def test_g1_a_write_that_grows_what_any_fleet_reaches_is_a_loosening(
    cfg, store, nets, runners, slot, row
):
    for kind, scope in SCOPES:  # every row, so nothing is left from the example before
        settings.set_value(cfg, kind, scope, "net", nets.get((kind, scope), {}))
        settings.set_value(cfg, kind, scope, "runner", runners.get((kind, scope), {}))
        settings.set_value(cfg, kind, scope, K, store.get((kind, scope, K), {}))
    settings.set_value(cfg, "fleet", "f1", A1, store.get(SLOTS[3], {}))
    before = isolation.load(cfg)
    after = {**before, slot: row}
    kind, scope, _key = slot
    why = isolation.write_loosens(cfg, before, after, "acme", scope if kind == "fleet" else "")
    for view in VIEWS:
        old, new = reach(cfg, before, *view), reach(cfg, after, *view)
        assert why or not grows(old, new), (view, old, new)
        moved = grows(old, new) and new is not None and old[0] != new[0]
        assert not moved or any(f"fleet {view[0]}" in r for r in why), (view, why)


STEP = st.tuples(
    st.sampled_from(["", "an agent pane"]),
    st.sampled_from(sorted(isolation.NET_RANK)),
    st.none() | st.lists(st.sampled_from(HOSTS), min_size=1, max_size=3, unique=True),
)


@given(st.lists(STEP, min_size=1, max_size=5))
@example([("an agent pane", "none", HOSTS[:1]), ("", "allowlist", None)])
@example([("", "none", HOSTS[:1]), ("an agent pane", "allowlist", None), ("", "web-vpn", None)])
@example([("", "web-vpn", HOSTS[2:]), ("an agent pane", "allowlist", None)])
def test_g2_no_host_is_stored_or_in_force_that_the_human_did_not_see(cfg, steps):
    audit = os.path.join(cfg.cct_dir, "isolation-audit.jsonl")
    settings.set_value(cfg, "fleet", "f1", K, ON)  # a cell: every set-net leaves an audit row
    settings.set_value(cfg, "fleet", "f1", "net", {})
    approved = ""
    for who, mode, allow in steps:
        old = eb.effective(cfg, "acme", "f1")
        rest = ["acme", mode, *([f"allow={','.join(allow)}"] if allow else [])]
        with pytest.MonkeyPatch.context() as m:
            m.setattr(isolation, "_not_human", lambda _cfg, who=who: who)
            try:
                eb.command(cfg, "set-net", rest, False, "f1")
            except CctError:  # refused, or not a valid command: nothing may have changed
                assert eb.effective(cfg, "acme", "f1") == old
                continue
        with open(audit, encoding="utf-8") as fh:
            said = " ".join(json.loads(fh.readlines()[-1]).get("loosens", []))
        assert not (who and said)
        approved += said
        new = eb.effective(cfg, "acme", "f1")
        assert all(h in approved for h in new["allow"])
        opened = {h for how, h in in_force(new) - in_force(old) if how == "direct"}
        assert mode == "full" or all(h in said for h in opened)
