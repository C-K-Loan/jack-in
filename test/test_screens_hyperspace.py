"""The Hyperspace workspace grid: static, demo-only, frames the shipped screens and nothing else."""

import json
import pathlib
import re

ROOT = pathlib.Path(__file__).resolve().parents[1]
SCREENS = ROOT / "dash" / "static" / "screens"
GRID = SCREENS / "hyperspace"
ADDED = [
    *sorted(GRID.iterdir()),
    ROOT / "dash" / "tests" / "test_hyperspace_ui.py",
    pathlib.Path(__file__),
]
SHIPPED = sorted(p.name for p in SCREENS.iterdir() if p.name != "hyperspace")


def test_demo_file_places_every_shipped_screen_once():
    demo = json.loads((GRID / "workspaces.demo.json").read_text())
    assert demo["demo"] is True
    assert 3 <= len(demo["workspaces"]) <= 4
    slides = [s for space in demo["workspaces"] for s in space["slides"]]
    assert len(SHIPPED) == 11
    assert sorted(slides) == SHIPPED
    assert all((SCREENS / s / "index.html").is_file() for s in slides)


def test_script_frames_only_the_shipped_screens():
    script = (GRID / "hyperspace.js").read_text()
    allowed = re.search(r"const SCREENS = \[(.*?)\];", script, re.DOTALL).group(1)
    assert sorted(re.findall(r'"([^"]+)"', allowed)) == SHIPPED
    assert re.findall(r'fetch\("([^"]*)"\)', script) == ["workspaces.demo.json"]
    assert script.count(".src = ") == 1
    assert 'card.frame.src = "../" + card.screen + "/index.html";' in script
    for word in (
        "innerHTML",
        "eval(",
        "?.",
        "new Function",
        "XMLHttpRequest",
        "WebSocket",
        "replaceChildren",
        "sendBeacon",
    ):
        assert word not in script, word


def test_own_grid_holds_placeholders_only():
    script = (GRID / "hyperspace.js").read_text()
    own = re.search(r"const OWN = \[(.*?)\n\];", script, re.DOTALL).group(1)
    slides = [
        s
        for group in re.findall(r"slides: \[(.*?)\]", own)
        for s in re.findall(r'"([^"]+)"', group)
    ]
    assert slides[0] == "attention"
    assert set(slides[1:]) == {"empty"}
    assert 'const STORE = "cct.hyperspace.demo";' in script


def test_page_uses_local_files_only():
    page = (GRID / "index.html").read_text()
    refs = re.findall(r'(?:src|href)="([^"]*)"', page)
    assert refs
    assert all((GRID / r).is_file() and "/" not in r for r in refs)
    assert "default-src 'none'" in page


def test_no_address_path_or_owner_name():
    banned = [r"https?:" + "//", r"\b\d{1,3}(\.\d{1,3}){3}\b", "/" + "home/", "c" + "kl"]
    hits = [
        (p.name, b) for p in ADDED for b in banned if re.search(b, p.read_text(), re.IGNORECASE)
    ]
    assert hits == []
