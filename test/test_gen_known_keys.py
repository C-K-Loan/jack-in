"""scripts/gen_known_keys.py regenerates cct/knownkeys.py and docs/CONFIG.md: run it in-process on a
small fake tree, so the generator itself is covered (it used to run only by hand)."""

import importlib.util
import pathlib
import sys

SCRIPT = pathlib.Path(__file__).resolve().parent.parent / "scripts" / "gen_known_keys.py"


def _load():
    spec = importlib.util.spec_from_file_location("gen_known_keys_under_test", SCRIPT)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_gkk_01_the_generator_writes_the_table_and_the_doc_and_keeps_hand_edited_docs(
    tmp_path, monkeypatch
):
    monkeypatch.setattr(sys, "path", list(sys.path))  # profile_keys() prepends ROOT
    gen = _load()
    (tmp_path / "cct").mkdir()
    (tmp_path / "bin").mkdir()
    (tmp_path / "docs").mkdir()
    (tmp_path / "bin" / "adir").mkdir()  # not a file: skipped
    (tmp_path / "bin" / "binary").write_bytes(b"\xff\xfe CCT_NOT_READ\n")  # undecodable: skipped
    (tmp_path / "cct" / "config.py").write_text(
        'a = "CCT_ROOT"\nb = "CCT_FRESH"  # a fresh doc\nc = "CCT_TEST_HOOK"\nd = "CCT_KEPT"\n'
        'e = "CCT_LATE"\nf = "CCT_LATE"  # doc found on the second mention\n'
    )
    monkeypatch.setattr(gen, "ROOT", tmp_path)
    assert gen.main() == 0  # first run: no table yet
    table = {}
    exec((tmp_path / "cct" / "knownkeys.py").read_text(), table)  # noqa: S102 - our own output
    keys = table["KNOWN_KEYS"]
    assert keys["CCT_FRESH"] == ("internal", "a fresh doc")
    assert keys["CCT_LATE"][1] == "doc found on the second mention"
    assert keys["CCT_TEST_HOOK"][0] == "test" and "CCT_NOT_READ" not in keys
    assert keys["CCT_ROOT"][1].startswith(
        "directory new agents start in"
    )  # a hand-written override
    # a doc someone edited by hand survives the next run
    text = (
        (tmp_path / "cct" / "knownkeys.py")
        .read_text()
        .replace('"CCT_KEPT": ("internal", "")', '"CCT_KEPT": ("internal", "hand edited")')
    )
    (tmp_path / "cct" / "knownkeys.py").write_text(text)
    assert gen.main() == 0
    again = {}
    exec((tmp_path / "cct" / "knownkeys.py").read_text(), again)  # noqa: S102
    assert again["KNOWN_KEYS"]["CCT_KEPT"] == ("internal", "hand edited")
    md = (tmp_path / "docs" / "CONFIG.md").read_text()
    assert "## internal" in md and "`CCT_FRESH` | a fresh doc" in md


def test_gkk_02_the_env_only_set_survives_regeneration_and_marks_the_doc(tmp_path, monkeypatch):
    monkeypatch.setattr(sys, "path", list(sys.path))
    gen = _load()
    for d in ("cct", "bin", "docs"):
        (tmp_path / d).mkdir()
    (tmp_path / "cct" / "config.py").write_text(
        'a = "CCT_DAEMON_ONLY"  # daemon knob\nb = "CCT_PLAIN"\n'
    )
    monkeypatch.setattr(gen, "ROOT", tmp_path)
    assert gen.main() == 0
    assert gen.existing_env_only() == set()
    kp = tmp_path / "cct" / "knownkeys.py"
    kp.write_text(
        kp.read_text().replace("frozenset(\n    {\n    }\n)", "frozenset({'CCT_DAEMON_ONLY'})")
    )
    assert gen.main() == 0
    ns: dict = {}
    exec(kp.read_text(), ns)  # noqa: S102 - our own output
    assert ns["ENV_ONLY"] == {"CCT_DAEMON_ONLY"}  # kept across regeneration
    md = (tmp_path / "docs" / "CONFIG.md").read_text()
    assert "| `CCT_DAEMON_ONLY` | **env-only**" in md and "| `CCT_PLAIN` | —" in md


def test_gkk_03_regenerating_on_the_committed_tree_is_a_no_op(tmp_path, monkeypatch):
    """The real tree: knownkeys.py and CONFIG.md come out byte-identical (family rows, hand-edited
    docs and tiers, the ENV_ONLY set and the ruff layout all survive a regenerate)."""
    import shutil

    root = SCRIPT.parent.parent
    monkeypatch.setattr(sys, "path", list(sys.path))
    gen = _load()
    shutil.copytree(root / "cct", tmp_path / "cct", ignore=shutil.ignore_patterns("__pycache__"))
    shutil.copytree(root / "bin", tmp_path / "bin")
    (tmp_path / "docs").mkdir()
    shutil.copy(root / "docs" / "CONFIG.md", tmp_path / "docs" / "CONFIG.md")
    monkeypatch.setattr(gen, "ROOT", tmp_path)
    assert gen.main() == 0
    assert (tmp_path / "cct" / "knownkeys.py").read_bytes() == (
        root / "cct" / "knownkeys.py"
    ).read_bytes()
    assert (tmp_path / "docs" / "CONFIG.md").read_bytes() == (
        root / "docs" / "CONFIG.md"
    ).read_bytes()


def test_gkk_04_a_hand_kept_family_row_survives_and_covers_its_members(tmp_path, monkeypatch):
    monkeypatch.setattr(sys, "path", list(sys.path))
    gen = _load()
    for d in ("cct", "bin", "docs"):
        (tmp_path / d).mkdir()
    (tmp_path / "cct" / "config.py").write_text(
        'a = "CCT_FAM_ONE"  # would be its own row\nb = "CCT_PLAIN"  # a "quoted" doc\n'
        'c = "CCT_OWN"\nd = "CCT_FAM_OWN"\n'
    )
    kp = tmp_path / "cct" / "knownkeys.py"
    kp.write_text(
        "KNOWN_KEYS = {\n"
        "    'CCT_FAM_': ('internal', 'family CCT_FAM_<X>: a hand-kept family row'),\n"
        "    'CCT_FAM_OWN': ('profile', 'an own row under a family stays'),\n"
        "}\n"
        "ENV_ONLY = frozenset({'CCT_FAM_'})\n"
    )
    monkeypatch.setattr(gen, "ROOT", tmp_path)
    assert gen.main() == 0
    first = (kp.read_text(), (tmp_path / "docs" / "CONFIG.md").read_text())
    ns: dict = {}
    exec(first[0], ns)  # noqa: S102 - our own output
    keys = ns["KNOWN_KEYS"]
    assert keys["CCT_FAM_"] == ("internal", "family CCT_FAM_<X>: a hand-kept family row")
    assert "CCT_FAM_ONE" not in keys and keys["CCT_FAM_OWN"][0] == "profile"
    assert keys["CCT_PLAIN"] == ("internal", "a 'quoted' doc") and "CCT_OWN" in keys
    assert ns["ENV_ONLY"] == {"CCT_FAM_"}
    assert "| `CCT_FAM_` | **env-only**" in first[1] and "CCT_FAM_ONE" not in first[1]
    assert gen.main() == 0  # and the second run changes nothing
    assert (kp.read_text(), (tmp_path / "docs" / "CONFIG.md").read_text()) == first


def test_gkk_05_a_doc_with_a_double_quote_is_written_with_single_quotes():
    gen = _load()
    assert gen._q('say "hi"') == "'say \"hi\"'" and gen._q("plain") == '"plain"'
