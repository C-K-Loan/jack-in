"""No grace for a security check: the plugin gate as a property (Fable lane 4; theme: plugins).

A service entry point may get one deploy of grace when its plugin is missing from CCT_PLUGINS
(lanes rule of 12-23). The checks that decide what a cell may do never do: they go by what
REALLY registered, whatever CCT_PLUGINS asks for and whatever sits in a plugins folder.

  G1  `plugins.require(name)` hands out a service only if that plugin registered one. Asking in
      CCT_PLUGINS for something that did not load (a typo, a path, a name that is not
      installed) never counts, and the refusal names the plugin and CCT_PLUGINS (rc 2).
  G2  The container gate (`containerrunner._preflight`, called by the launch preflight
      and by `prepare`) refuses a cell exactly when its settings are on and ask for fetch or the
      setting without its plugin registered; a cell that is off, or asks for
      neither, is never refused for a plugin.
  G3  A refusal loads nothing: no plugin is imported or registered on demand, although the real
      `fetch` plugin sits in this checkout's plugins/ folder.

The registered services are set directly (what a loaded plugin leaves behind); CCT_PLUGINS only
ever names things that cannot load, so the property is about the check and not about the loader
(the loader's allowlist is test_prop_plugins.py).
"""

import sys

import proptest_gens  # noqa: F401  (registers and loads the gate / deep profile)
import pytest
from hypothesis import example, given
from hypothesis import strategies as st

from cct import containerrunner, plugins, settings
from cct.config import Config
from cct.errors import EXIT_BLOCKED, CctError

SEAMS = ("fetch",)
ASKED = st.lists(
    st.sampled_from(["", "nosuch", "fetchx", "../fetch", "fetch/..", "/nope", "no pe"]), max_size=4
).map(",".join)
REGISTERED = st.sets(st.sampled_from(SEAMS))
CELL = st.fixed_dictionaries(
    {
        "state": st.sampled_from(["on", "off"]),
        "fetch": st.booleans(),
        "model": st.sampled_from(["local", "openrouter"]),
    }
)


@pytest.fixture(scope="module")
def env(tmp_path_factory):
    home = tmp_path_factory.mktemp("plggate")
    return {
        "HOME": str(home),
        "CCT_DIR": str(home / "cct"),
        "CCT_ROOT": str(home / "Agent"),
        "CCT_PROFILE": str(home / "no-such-profile"),
        "CCT_TEST_MODE": "1",
        "CCT_RUNNER_CONTAINER": "on",
    }


def _outcome(call):
    """What a check did: the value it returned, or the refusal's (rc, text)."""
    try:
        return "ok", call()
    except CctError as e:
        return "refused", (e.exit_code, str(e))


def _with_registered(registered, call):
    """Run `call` with exactly `registered` services present; return (outcome, what changed)."""
    saved = plugins.SERVICES, plugins._loaded, plugins._warned
    services = {name: f"service-of-{name}" for name in registered}
    plugins.SERVICES, plugins._loaded, plugins._warned = dict(services), set(registered), set()
    imported = set(sys.modules)
    try:
        out = call()
        grew = (services != plugins.SERVICES, plugins._loaded != set(registered))
        # cct's own lazy imports (the gate reads the egress rules) are no plugin
        new = sorted(m for m in set(sys.modules) - imported if m.startswith("cct_plugin_"))
        return out, (*grew, new)
    finally:
        plugins.SERVICES, plugins._loaded, plugins._warned = saved


@given(ASKED, REGISTERED, st.sampled_from([*SEAMS, "nosuch", ""]))
@example("nosuch,../fetch", set(), "fetch")
@example("", {"fetch"}, "fetch")
def test_g1_g3_a_requirement_is_met_only_by_what_registered(env, asked, registered, name):
    cfg = Config.from_env({**env, "CCT_PLUGINS": asked})
    (kind, got), changed = _with_registered(
        registered, lambda: _outcome(lambda: plugins.require(cfg, name, "a cell"))
    )
    want = ("ok", f"service-of-{name}") if name in registered else ("refused", EXIT_BLOCKED)
    assert (kind, got if kind == "ok" else got[0]) == want  # G1
    assert kind == "ok" or (f"'{name}'" in got[1] and "CCT_PLUGINS" in got[1])
    assert changed == (False, False, [])  # G3


@given(ASKED, REGISTERED, CELL)
@example("nosuch", set(), {"state": "on", "fetch": True, "model": "local"})
@example("", {"fetch"}, {"state": "on", "fetch": True, "model": "local"})
@example("fetchx", set(), {"state": "off", "fetch": True, "model": "local"})
def test_g2_g3_the_container_gate_refuses_exactly_the_cells_missing_their_plugin(
    env, asked, registered, cell
):
    cfg = Config.from_env({**env, "CCT_PLUGINS": asked})
    settings.set_value(cfg, "fleet", "f1", "isolation", cell)
    (kind, got), changed = _with_registered(
        registered, lambda: _outcome(lambda: containerrunner._preflight(cfg, "acme", "f1"))
    )
    needs = ["fetch"] if cell["fetch"] and cell["state"] == "on" else []
    missing = [n for n in needs if n not in registered]
    assert kind == ("refused" if missing else "ok")  # G2
    assert not missing or (got[0] == EXIT_BLOCKED and f"'{missing[0]}'" in got[1])
    assert changed == (False, False, [])  # G3
