"""The read-only /screens/<name>/<file> route of the dash: the shipped screen files, no other."""

import http.client
import importlib.util
import pathlib
import threading

import pytest
from conftest import REPO

DASH = pathlib.Path(REPO) / "dash"


@pytest.fixture
def dash(monkeypatch, tmp_path):
    for name in ("HOME", "CCT_DIR"):
        monkeypatch.setenv(name, str(tmp_path))
    monkeypatch.setenv("CCT_DASH_LOCAL_CHECK", "off")
    monkeypatch.syspath_prepend(str(DASH))
    spec = importlib.util.spec_from_file_location("dash_app_screens", DASH / "app.py")
    app = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(app)
    root = tmp_path / "screens"
    (root / "demo").mkdir(parents=True)
    monkeypatch.setattr(app, "SCREENS_DIR", str(root))
    srv = app.ThreadingHTTPServer(("localhost", 0), app.H)
    threading.Thread(target=srv.serve_forever, daemon=True).start()

    def get(path, headers=None):
        conn = http.client.HTTPConnection("localhost", srv.server_address[1], timeout=20)
        conn.request("GET", path, headers=headers or {})
        res = conn.getresponse()
        out = res.status, res.getheader("Content-Type"), res.read()
        conn.close()
        return out

    yield root, get
    srv.shutdown()
    srv.server_close()


@pytest.mark.parametrize(
    ("name", "ctype"),
    [
        ("index.html", "text/html; charset=utf-8"),
        ("app.js", "text/javascript; charset=utf-8"),
        ("style.css", "text/css; charset=utf-8"),
        ("demo.json", "application/json"),
    ],
)
def test_serves_a_screen_file(dash, name, ctype):
    root, get = dash
    (root / "demo" / name).write_text("{}")
    assert get(f"/screens/demo/{name}?x=1") == (200, ctype, b"{}")


def test_refuses_everything_else(dash, tmp_path):
    root, get = dash
    (tmp_path / "outside.js").write_text("secret")
    (root / "demo" / "link.js").symlink_to(tmp_path / "outside.js")
    (root / "demo" / "App.js").write_text("x")
    (root / "demo" / "note.txt").write_text("x")
    for path in ("/screens/demo/missing.js", "/screens/demo/link.js"):
        status, _, body = get(path)
        assert status == 404 and b"no such screen file" in body, path
    for path in (
        "/screens/demo/App.js",
        "/screens/demo/note.txt",
        "/screens/../outside.js",
        "/screens/demo/../../outside.js",
        "/screens/%2e%2e/outside.js",
        "/screens/demo/%2e%2e",
    ):
        status, _, body = get(path)
        assert status == 404 and b"secret" not in body, path


def test_same_guard_as_the_other_reads(dash):
    root, get = dash
    (root / "demo" / "app.js").write_text("x")
    assert get("/screens/demo/app.js", {"X-Forwarded-For": "proxy"})[0] == 403
