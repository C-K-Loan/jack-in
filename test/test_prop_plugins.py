"""The plugin loader's allowlist as a property (Fable lane 4, implicit invariants; theme 2).

  P1  Whatever `CCT_PLUGINS` says, `plugins.load` imports only plain names from that list, each at
      most once and in list order, and only from a folder that really lies under
      `<CCT_DIR>/plugins` (or the repo's `plugins/`). A name with a path in it, a name with no
      plugin, and a plugin that exists somewhere else on disk are never imported; a plugin
      folder that is a symlink out of the allowlist stops the load with a refusal, and what was
      imported before the refusal obeys the same rule.

The folder shapes are fixed (built once per module); the generated part is the CCT_PLUGINS text.
X4 (a symlinked submodule, reviews/FABLE-INVARIANTS-2026-12-23.md) is the last test: an installed
plugin with a link that leaves its folder is refused.
"""

import json
import os
import sys

import proptest_gens  # noqa: F401  (registers and loads the gate / deep profile)
import pytest
from hypothesis import example, given
from hypothesis import strategies as st

from cct import plugins
from cct.config import Config
from cct.errors import EXIT_USAGE, CctError

SRC = "PLUGIN = {'name': %r, 'version': '1'}\n\n\ndef register(api):\n    pass\n"
REAL = ("pgood", "pother")  # installed, plain folders
TOKENS = [
    *REAL, "pabsent", "pesc", "pelsewhere", "../pelsewhere", "pgood/..", "/pgood", ".pgood",
    " pgood ", "", "p good", "PGOOD",
]  # fmt: skip


def _manifest(d):
    requires = {"python": {"stdlib": True}, "host": {"os": ["linux", "macos"]}}
    man = {"name": d.name, "version": "1", "description": "x", "requires": requires}
    (d / "plugin.json").write_text(json.dumps(man))


@pytest.fixture(scope="module")
def world(tmp_path_factory):
    home = tmp_path_factory.mktemp("plgprop")
    base, outside = home / "cct" / "plugins", home / "elsewhere"
    for d in (*(base / n for n in REAL), outside / "pelsewhere", outside / "target"):
        d.mkdir(parents=True)
        (d / "__init__.py").write_text(SRC % d.name)
        _manifest(d)
    (base / "pesc").symlink_to(outside / "target")  # a link that leaves the allowlist
    _private(home)
    yield {"HOME": str(home), "CCT_DIR": str(home / "cct")}, os.path.realpath(base)
    _forget()


def _private(top):
    """An installed plugin that others can write is refused; the umask of a run must not decide."""
    for p in (top, *top.rglob("*")):
        if not p.is_symlink():
            p.chmod(p.stat().st_mode & ~0o022)


def _plugin_modules():
    return {k: v for k, v in sys.modules.items() if k.startswith("cct_plugin_p")}


def _forget():
    plugins._loaded.clear()
    plugins._warned.clear()
    return [sys.modules.pop(k) for k in _plugin_modules()]


@given(st.lists(st.sampled_from(TOKENS), max_size=6).map(",".join))
@example("pgood,pesc,pother")
@example("pother,../pelsewhere,pabsent,pgood,pgood")
def test_p1_only_plain_listed_names_load_and_only_from_the_allowlist(world, wanted):
    env, base = world
    _forget()  # every example starts with nothing loaded (no function fixture under @given)
    asked = [t.strip() for t in wanted.split(",")]
    refused = False
    try:
        got = plugins.load(Config.from_env({**env, "CCT_PLUGINS": wanted}))
    except CctError:
        refused, got = True, sorted(plugins._loaded)
    plain = list(dict.fromkeys(t for t in asked if t in REAL))
    before_esc = asked[: asked.index("pesc")] if "pesc" in asked else asked
    assert refused == ("pesc" in asked)  # the escaping link is refused, never skipped or loaded
    assert sorted(got) == sorted(t for t in plain if t in before_esc)
    assert refused or got == plain  # list order, each once
    mods = _plugin_modules()
    assert sorted(mods) == sorted(f"cct_plugin_{n}" for n in got)
    assert all(os.path.realpath(m.__file__).startswith(base + os.sep) for m in mods.values())


@pytest.fixture
def clean_loader():
    _forget()
    yield
    _forget()


def test_x4_a_submodule_that_is_a_symlink_out_of_the_allowlist_is_refused(tmp_path, clean_loader):
    plugin, outside = tmp_path / "cct" / "plugins" / "px4", tmp_path / "elsewhere"
    plugin.mkdir(parents=True)
    outside.mkdir()
    _manifest(plugin)
    (outside / "helper.py").write_text("RAN = True\n")
    (plugin / "helper.py").symlink_to(outside / "helper.py")
    (plugin / "__init__.py").write_text(
        "PLUGIN = {'name': 'px4', 'version': '1'}\n\n\n"
        "def register(api):\n    from . import helper  # noqa: F401\n"
    )
    _private(tmp_path)  # so that only the link is left to refuse
    cfg = Config.from_env(
        {"HOME": str(tmp_path), "CCT_DIR": str(tmp_path / "cct"), "CCT_PLUGINS": "px4"}
    )
    with pytest.raises(CctError) as refused:
        plugins.load(cfg)
    assert refused.value.exit_code == EXIT_USAGE  # no message to match until X4 is fixed
