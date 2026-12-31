"""The thought-streams and mission-progress screens: static, self-contained, invented demo data."""

import json
import pathlib
import re

import pytest

ROOT = pathlib.Path(__file__).resolve().parents[1]
SCREENS = ROOT / "dash" / "static" / "screens"
NAMES = ["thought-streams", "mission-progress"]
ADDED = [p for n in NAMES for p in sorted((SCREENS / n).iterdir())] + [pathlib.Path(__file__)]


@pytest.mark.parametrize("name", NAMES)
def test_demo_parses_and_page_uses_local_files(name):
    folder = SCREENS / name
    assert json.loads((folder / "demo.json").read_text())["demo"] is True
    page = (folder / "index.html").read_text()
    refs = [r for r in re.findall(r'(?:src|href)="([^"]*)"', page) if r != "data:,"]
    assert refs
    assert all((folder / r).is_file() and "/" not in r for r in refs)
    script = next(folder.glob("*.js")).read_text()
    assert "var SRC = '';" in script
    assert "url.origin === location.origin" in script


def test_no_address_path_or_owner_name():
    banned = [r"https?:" + "//", r"\b\d{1,3}(\.\d{1,3}){3}\b", "/" + "home/", "c" + "kl"]
    hits = [
        (p.name, b) for p in ADDED for b in banned if re.search(b, p.read_text(), re.IGNORECASE)
    ]
    assert hits == []
