"""Every CCT_* name the code mentions is in the KNOWN_KEYS table (and docs/CONFIG.md)."""

from __future__ import annotations

import importlib.util
import pathlib
import re

from cct.knownkeys import KNOWN_KEYS

ROOT = pathlib.Path(__file__).resolve().parent.parent
NAME = re.compile(r"\bCCT_[A-Z0-9_]*[A-Z0-9]\b")
FAMILIES = [k for k in KNOWN_KEYS if k.endswith("_")]


def _mentioned() -> set[str]:
    files = [f for d in ("cct", "plugins") for f in sorted((ROOT / d).rglob("*.py"))]
    files += sorted((ROOT / "bin").glob("*"))
    out: set[str] = set()
    for f in (f for f in files if f.is_file()):
        out |= set(NAME.findall(f.read_text(encoding="utf-8", errors="replace")))
    return out


def test_every_cct_name_in_the_code_is_in_the_table():
    missing = sorted(
        n for n in _mentioned() if n not in KNOWN_KEYS and not n.startswith(tuple(FAMILIES))
    )
    assert not missing, (
        f"{missing}: run `python3 scripts/gen_known_keys.py` and give new keys a doc line"
    )


def test_tiers_are_valid_and_config_md_lists_every_key():
    md = (ROOT / "docs" / "CONFIG.md").read_text(encoding="utf-8")
    for key, (tier, _doc) in KNOWN_KEYS.items():
        assert tier in {"profile", "internal", "test"}, key
        assert f"`{key}`" in md, f"{key} missing from docs/CONFIG.md (regenerate it)"


def test_the_profile_tier_is_exactly_the_profile_allowlist():
    from cct.config import _KNOWN_PROFILE_KEYS

    profile_tier = {k for k, (t, _d) in KNOWN_KEYS.items() if t == "profile"}
    assert profile_tier == {k for k in _KNOWN_PROFILE_KEYS if k in KNOWN_KEYS}


def test_the_generator_lists_the_keys_only_the_dash_runner_reads():
    script = ROOT / "scripts" / "gen_known_keys.py"
    spec = importlib.util.spec_from_file_location("gen_known_keys_for_dash_keys", script)
    gen = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(gen)
    assert set(gen.DASH_KEYS) <= set(gen.source_names()) & set(KNOWN_KEYS)
