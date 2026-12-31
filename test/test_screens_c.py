"""The standalone screens: demo data parses, only relative references, nothing private."""

import json
import pathlib
import re

import pytest

ROOT = pathlib.Path(__file__).resolve().parents[1]
SCREENS = [ROOT / "dash" / "static" / "screens" / n for n in ("pr-review", "swarm-report")]
FILES = [p for d in SCREENS for p in sorted(d.iterdir())] + [pathlib.Path(__file__).resolve()]
# built from pieces so this file passes its own scan
BANNED = {
    "url": r"(?:https?|wss?)" + "://",
    "ip": r"\b(?:\d{1,3}\.){3}\d{1,3}\b",
    "home": "/" + "home/",
    "owner": "c" + "kl",
    "protocol-relative": r"""["'(=]\s*/""" + r"/[a-z0-9]",
}


@pytest.mark.parametrize("screen", SCREENS, ids=lambda d: d.name)
def test_page_is_self_contained(screen):
    assert json.loads((screen / "demo.json").read_text())
    html = (screen / "index.html").read_text()
    refs = re.findall(r'(?:src|href|action)="([^"]*)"', html)
    assert sorted(refs) == ["app.js", "style.css"]
    assert "default-src 'none'" in html and "connect-src 'self'" in html
    js = (screen / "app.js").read_text()
    assert 'const SRC = "";' in js and '"demo.json"' in js
    assert js.count("fetch(") == 1
    sinks = "innerHTML eval( location XMLHttpRequest WebSocket sendBeacon window.open"
    for sink in sinks.split():
        assert sink not in js, sink
    assert "url(" not in (screen / "style.css").read_text()


@pytest.mark.parametrize("name", BANNED)
def test_no_address_path_or_owner(name):
    hits = [p.name for p in FILES if re.search(BANNED[name], p.read_text(), re.IGNORECASE)]
    assert hits == []
