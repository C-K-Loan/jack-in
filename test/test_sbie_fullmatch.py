"""`$` with `.match` lets a last newline through: every sbie pattern that judges a whole value."""

import json

import pytest

from plugins.sbie import sbiecfg, sbieiso, sbieroots, sbieui


@pytest.mark.parametrize("key", ["stage_root", "apps_root", "box_root"])
def test_a_root_path_with_a_last_newline_is_refused(key):
    with pytest.raises(sbieroots.RootsError):
        sbieroots._check_one(key, "D:\\Apps\n")


@pytest.mark.parametrize(
    "value",
    ["D:\\q\n", "\\\\host-a\\share\\q\n", "\\\\host-a\\share\\q\tz", "\\\\host-a\n\\share\\q"],
)
def test_a_quarantine_with_a_control_character_is_refused(value):
    with pytest.raises(sbieroots.RootsError):
        sbieroots.check_quarantine(value)


def test_a_box_name_with_a_last_newline_or_other_digits_is_in_no_set():
    roots = sbieroots.Roots("D:\\s", "D:\\g", "D:\\b")
    sets = sbieroots.RootSets((sbieroots.RootSet(0, 99, roots),))
    assert sets.get("Cell_01") is not None
    assert sets.get("Cell_01\n") is None and sets.get("Cell_\u0663\u0663") is None


def test_a_section_name_with_a_last_newline_is_no_cell_section(monkeypatch):
    seen = []
    monkeypatch.setattr(sbieiso, "parse_sections", lambda _text: {"Cell_01\n": [], "Cell_02": []})
    monkeypatch.setattr(sbieiso, "check_section", lambda name, *_a: seen.append(name) or [])
    sbieiso.check_ini_text("")
    assert seen == ["Cell_02"]


def test_an_activitywatch_host_with_a_last_newline_is_refused():
    assert sbiecfg.parse_aw({"host": "host-a"})[0] is not None
    assert sbiecfg.parse_aw({"host": "host-a\n"})[0] is None


def test_a_pinned_hash_with_a_last_newline_is_not_taken(tmp_path):
    path = tmp_path / "config.json"
    name = next(iter(sbiecfg.PINNED_FILES))
    path.write_text(json.dumps({"sevenzip_sha256": {name: "0" * 64 + "\n"}}))
    assert not sbiecfg.load_config(str(path)).sevenzip_sha256


@pytest.mark.parametrize("pair", [("a\n", "1"), ("a", "1\n")])
def test_a_dependency_with_a_last_newline_is_left_out(tmp_path, pair):
    path = tmp_path / "deps.json"
    path.write_text(json.dumps({pair[0]: pair[1], "b": "2"}))
    assert sbiecfg.read_deps(str(path))[0] == {"b": "2"}


def test_an_element_type_with_a_last_newline_is_unknown():
    assert sbieui.UiVerbs._element("e1", {"type": "Button"}, 0, "")["type"] == "Button"
    assert sbieui.UiVerbs._element("e1", {"type": "Button\n"}, 0, "")["type"] == "Unknown"


def test_a_sid_with_a_last_newline_is_refused():
    sbieiso._check_sid("S-1-5-21-1-2-3-4")
    with pytest.raises(ValueError, match="SID"):
        sbieiso._check_sid("S-1-5-21-1-2-3-4\n")
