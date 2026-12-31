"""The two demo-only screens: synthetic data, relative references, nothing private."""

import json
import pathlib
import re

import pytest

SCREENS = pathlib.Path(__file__).resolve().parents[1] / "dash" / "static" / "screens"
NAMES = ("home-services", "my-apps")
FILES = {"index.html", "style.css", "app.js", "demo.json"}
# spelled in pieces so that this file passes its own search
FORBIDDEN = (
    r"https?:" + "//",
    r"wss?:" + "//",
    r"\b\d{1,3}(\.\d{1,3}){3}\b",
    "/ho" + "me/",
    "ck" + "l",
    r"(?<!@)\b(tor" "rent|down" "load|str" "eam|mov" "ie|mus" "ic|ga" "me|med" "ia)",
)


@pytest.mark.parametrize("name", NAMES)
def test_demo_data(name):
    folder = SCREENS / name
    assert {p.name for p in folder.iterdir()} == FILES
    data = json.loads((folder / "demo.json").read_text())
    assert data["hint"] and data["items"]
    keys = {frozenset(item) for item in data["items"]}
    assert len(keys) == 1
    assert {item["state"] for item in data["items"]} <= {"ok", "warn", "down"}


@pytest.mark.parametrize("name", NAMES)
def test_only_relative_references(name):
    page = (SCREENS / name / "index.html").read_text()
    assert re.findall(r'(?:src|href)="([^"]*)"', page) == ["style.css", "app.js"]
    assert ">demo data<" in page
    script = (SCREENS / name / "app.js").read_text()
    assert re.findall(r"fetch\(([^)]*)\)", script) == ['"demo.json"']
    for word in ("XMLHttpRequest", "WebSocket", "EventSource", "location", "innerHTML", "eval("):
        assert word not in script
    assert "url(" not in (SCREENS / name / "style.css").read_text()


def test_nothing_private():
    files = [p for name in NAMES for p in (SCREENS / name).iterdir()]
    for path in [*files, pathlib.Path(__file__)]:
        text = path.read_text()
        assert [p for p in FORBIDDEN if re.search(p, text, re.IGNORECASE)] == [], path.name
