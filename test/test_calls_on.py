"""POST /api/calls/on (plugins/calls/dash.py): the human's "turn calls on".

It removes the file of the kill switch. The place is in a temp folder.
"""

import importlib.util
import json
import os
import types
from pathlib import Path

import pytest

DASH = Path(__file__).resolve().parent.parent / "plugins" / "calls" / "dash.py"


@pytest.fixture
def lab(tmp_path, monkeypatch):
    spec = importlib.util.spec_from_file_location("cct_calls_dash_on", DASH)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    ask = tmp_path / "ask" / "off"
    ask.parent.mkdir()
    ask.touch()
    monkeypatch.setattr(mod.toolsock, "OFF", str(ask))
    monkeypatch.setenv("CCT_DIR", str(tmp_path))
    for name in ("HOST", "DASH", "HELD"):  # no call host, whatever this computer has
        monkeypatch.setattr(mod.oldhost, name, str(tmp_path / name))
    out = types.SimpleNamespace(mod=mod, ask=ask, mode="enforce", human=True)
    app = types.SimpleNamespace(
        local_check_mode=lambda: out.mode,
        browser_like=lambda _headers: out.human,
        LOOPBACK_ADDRS=("127.0.0.1",),
        own_addrs=lambda: {"127.0.0.1"},
        peer_header_verdict=lambda value, _mine: ("" if value == "192.0.2.7" else "no", "", True),
    )

    def post(peer="192.0.2.7"):
        h = types.SimpleNamespace(headers={"X-Cct-Peer": peer}, client_address=("127.0.0.1", 1))
        return mod.POST_ROUTES["/api/calls/on"](app, h, {})

    out.post = post
    out.log = tmp_path / "calls.jsonl"
    return out


def test_it_switches_calls_on_and_writes_it_down(lab):
    assert lab.post() == (200, {"ok": True})
    assert not lab.ask.exists()
    [row] = map(json.loads, lab.log.read_text().splitlines())
    assert (row["ev"], row["peer"]) == ("on", "192.0.2.7")
    assert lab.post() == (200, {"ok": True})  # nothing asked: fine


def test_only_the_owners_page_may(lab):
    assert lab.post(peer="192.0.2.9")[0] == 403
    lab.human = False
    assert lab.post()[0] == 403
    lab.human, lab.mode = True, "report"
    assert lab.post()[0] == 503
    assert lab.ask.exists() and not lab.log.exists()


def test_no_record_no_change(lab):
    lab.log.mkdir()
    assert lab.post() == (503, {"ok": False, "error": "cannot write the call log"})
    assert lab.ask.exists()


def test_a_request_that_cannot_be_removed_is_said(lab):
    lab.ask.unlink()
    lab.ask.mkdir()
    status, answer = lab.post()
    assert (status, answer["error"].startswith("cannot remove ")) == (503, True)


def test_an_old_host_still_holds_it(lab, monkeypatch):
    held = Path(lab.mod.oldhost.HELD)
    held.touch()
    monkeypatch.setattr(lab.mod.oldhost, "_owners", lambda: (7001, 7002))
    status, answer = lab.post()
    assert status == 503
    assert answer["error"].endswith("as root on the call computer: rm /var/lib/cct-call/held/off")
    assert held.exists() and not lab.ask.exists()
    assert lab.mod.state(None, None)[1]["off"] is True
    monkeypatch.setattr(lab.mod.oldhost, "_owners", lambda: (7002, 7002))  # migrated
    assert lab.mod.state(None, None)[1]["off"] is False


def test_the_tools_serve_the_owner_of_the_audio_folder(lab, monkeypatch):
    """On an old host the app is another user than the dash: that one is served."""
    fake = types.SimpleNamespace(
        stat=lambda path: types.SimpleNamespace(st_uid={"/x/host": 7001}[path]), path=os.path
    )
    monkeypatch.setattr(lab.mod, "os", fake)
    monkeypatch.setattr(lab.mod, "HOST_SOCK", "/x/host/audio.sock")
    monkeypatch.setattr(lab.mod.toolsock, "ToolServer", lambda uid, *_a, **_k: uid)
    monkeypatch.setattr(lab.mod.native, "Native", lambda *_a, **_k: None)
    call = types.SimpleNamespace(
        smoke=True,
        smoke_ls=(),
        sim=False,
        clone=None,
        over=None,
        log_tool=None,
        _serve=lambda tools: tools,
    )
    app = types.SimpleNamespace(CALL_AGENT="call-master", AGENT_ROOT="/x", _cct=None)
    assert lab.mod.Call.open_tools(call, app) == 7001
