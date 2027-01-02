"""The bundled-skills screen: a static page with synthetic demo data and nothing private in it."""

import json
import pathlib
import re

import pytest

ROOT = pathlib.Path(__file__).resolve().parents[1]
SCREEN = ROOT / "dash" / "static" / "screens" / "bundled-skills"
ADDED = [*sorted(SCREEN.iterdir()), pathlib.Path(__file__)]


def test_demo_parses():
    data = json.loads((SCREEN / "demo.json").read_text())
    assert data["group"]
    assert 4 <= len(data["skills"]) <= 6
    assert all(s["name"] and s["about"] for s in data["skills"])


def test_page_stays_local():
    page = (SCREEN / "index.html").read_text()
    refs = re.findall(r'(?:src|href)="([^"]*)"', page)
    assert sorted(refs) == ["app.js", "style.css"]
    assert "default-src 'self'" in page
    assert 'const SRC = "";' in (SCREEN / "app.js").read_text()


@pytest.mark.parametrize("path", ADDED, ids=lambda p: p.name)
def test_nothing_of_a_real_network(path):
    text = path.read_text()
    for bad in (r"https?:" "//", r"\b\d{1,3}(\.\d{1,3}){3}\b", "/" + "home/", "(?i)c" + "kl"):
        assert not re.search(bad, text), bad
