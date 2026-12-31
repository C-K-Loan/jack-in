"""Shipped screens token-flow and agent-heartbeat: standalone, synthetic demo data only."""

from __future__ import annotations

import json
import pathlib
import re

import pytest

SCREENS = pathlib.Path(__file__).resolve().parents[1] / "dash" / "static" / "screens"
NAMES = ("token-flow", "agent-heartbeat")
# split so that this file passes its own check
BANNED = re.compile(
    "|".join(("https?:" + "//", r"\d+\.\d+\.\d+\.\d+", "/" + "home/", "c" + "kl")), re.IGNORECASE
)


@pytest.mark.parametrize("name", NAMES)
def test_screen_is_standalone_and_clean(name: str) -> None:
    folder = SCREENS / name
    files = sorted(p.name for p in folder.iterdir())
    assert files == ["demo.json", "index.html", "screen.css", "screen.js"]
    for path in [folder / f for f in files] + [pathlib.Path(__file__)]:
        assert not BANNED.search(path.read_text()), path.name
    html = (folder / "index.html").read_text()
    assert re.findall(r'(?:src|href)="([^"]*)"', html) == ["data:,", "screen.css", "screen.js"]
    script = (folder / "screen.js").read_text()
    assert "get('src') || ''" in script
    assert "fetch(SRC || 'demo.json'" in script and script.count("fetch(") == 1
    assert not re.search(
        r"XMLHttpRequest|WebSocket|sendBeacon|EventSource|eval\(|innerHTML|import\(", script
    )


@pytest.mark.parametrize("name", NAMES)
def test_demo_data_parses(name: str) -> None:
    data = json.loads((SCREENS / name / "demo.json").read_text())
    assert [o["name"] for o in data["orgs"]] == ["Studio", "Research", "Home"]
    assert all(o["fleets"] for o in data["orgs"])
