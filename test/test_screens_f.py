"""The two demo-only screens: synthetic data beside the page, no source and nothing outbound."""

import json
import pathlib
import re

import pytest

ROOT = pathlib.Path(__file__).resolve().parents[1]
NAMES = ("mission-stats", "human-digest")
SCREENS = [ROOT / "dash" / "static" / "screens" / name for name in NAMES]
FILES = [p for d in SCREENS for p in sorted(d.iterdir())] + [pathlib.Path(__file__)]
BANNED = (r"https?:" + "//", r"\b\d{1,3}(\.\d{1,3}){3}\b", "/" + "home/", "c" + "kl")


@pytest.mark.parametrize("screen", SCREENS, ids=NAMES)
def test_page_is_demo_only(screen):
    json.loads((screen / "demo.json").read_text())
    page = (screen / "index.html").read_text()
    refs = re.findall(r'(?:src|href|action)="([^"]*)"', page)
    assert sorted(refs) == ["screen.css", "screen.js"]
    assert ">demo data<" in page
    script = (screen / "screen.js").read_text()
    assert re.findall(r"fetch\(([^)]*)\)", script) == ['"demo.json"']
    for word in ("XMLHttpRequest", "WebSocket", "EventSource", "sendBeacon", "location", "Storage"):
        assert word not in script
    assert "url(" not in (screen / "screen.css").read_text()


@pytest.mark.parametrize("pattern", BANNED)
def test_no_address_path_or_owner(pattern):
    assert [p.name for p in FILES if re.search(pattern, p.read_text(), re.IGNORECASE)] == []
