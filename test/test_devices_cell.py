"""DEVC: the in-cell Flipper client (etc/org-agent/flipper_rpc.py) — framing, the transmit
filter, the CLI dispatch. No serial port, no protobuf dependency: the engine is a fake.
"""

from __future__ import annotations

import importlib.util
from pathlib import Path

import pytest
from conftest import REPO

_SRC = Path(REPO) / "etc" / "org-agent" / "flipper_rpc.py"


@pytest.fixture
def rpc(monkeypatch, tmp_path):
    spec = importlib.util.spec_from_file_location("flipper_rpc_under_test", _SRC)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    monkeypatch.setattr(mod, "FlipperEngine", mod.FakeEngine)
    monkeypatch.setattr(mod, "INIT_ENVIRON", str(tmp_path / "environ"))  # absent: no container
    return mod


class _Stream:
    """A byte stream with the pyserial-ish `.read(n)` the framing reader uses."""

    def __init__(self, data=b""):
        self.d = data
        self.i = 0

    def read(self, n):
        r = self.d[self.i : self.i + n]
        self.i += len(r)
        return r


def test_devc_01_the_frame_is_varint_size_then_payload(rpc):
    assert rpc.frame(b"") == b"\x00"
    assert rpc.frame(b"abc") == b"\x03abc"
    assert rpc.frame(b"x" * 300)[:2] == bytes((0xAC, 0x02))  # two varint bytes past 127
    assert rpc.read_frame(_Stream(rpc.frame(b"hello"))) == b"hello"
    assert rpc.read_frame(_Stream(b"")) is None  # EOF
    assert rpc.read_frame(_Stream(b"\x00")) == b""
    with pytest.raises(ValueError, match="not a frame"):
        rpc.read_frame(_Stream(b"\xff" * 8))  # a varint that never ends
    with pytest.raises(ValueError, match="short frame"):
        rpc.read_frame(_Stream(b"\x05ab"))  # a truncated payload


def test_devc_02_the_transmit_filter_matrix(rpc, monkeypatch):
    assert rpc.transmit_mode() == "filtered"  # the default (decision e), also when unreadable
    assert len(rpc.METHODS) == 8
    for name, method in rpc.METHODS.items():  # storage, status, screen: in either spelling
        assert rpc.refused(name) is None and rpc.refused(method) is None
    # SWEEP-FAIL-OPEN P1-5: everything else, whatever the firmware calls it. The old name list
    # knew neither the real app names nor a reboot or a virtual display.
    for method in (
        "app",
        "app_start",
        "rpc_app_start",
        "rpc_app_button_press",
        "rpc_gpio_set",
        "gui_send_input",
        "rpc_gui_send_input_event_request",
        "rpc_system_reboot",
        "rpc_start_virtual_display",
        "rpc_storage_delete",
        "RPC_STORAGE_LIST",
        "",
    ):
        why = rpc.refused(method)
        assert why is not None and "filtered" in why and "transmit=full" in why, method


def test_devc_05_the_mode_is_the_containers_never_the_callers(rpc, monkeypatch):
    monkeypatch.setenv("CCT_DEVICES_TRANSMIT", "full")  # the caller's own word
    assert rpc.transmit_mode() == "filtered"
    for env, mode in (
        (b"HOME=/state\0CCT_DEVICES_TRANSMIT=full\0", "full"),
        (b"CCT_DEVICES_TRANSMIT=filtered\0", "filtered"),
        (b"XCCT_DEVICES_TRANSMIT=full\0", "filtered"),
        (b"CCT_DEVICES_TRANSMIT=fuller\0", "filtered"),
        (b"NOTE=CCT_DEVICES_TRANSMIT=full\0", "filtered"),
        (b"", "filtered"),
    ):
        Path(rpc.INIT_ENVIRON).write_bytes(env)
        assert rpc.transmit_mode() == mode, env
        assert (rpc.refused("app") is None) is (mode == "full"), env


def test_devc_03_the_cli_dispatch(rpc, monkeypatch, capsys):
    monkeypatch.delenv("CCT_FLIPPER_DEV", raising=False)
    engine = rpc.FakeEngine({"device_info": {"fw": "x"}, "storage_list": ["a", "b"]})
    monkeypatch.setattr(rpc, "FlipperEngine", lambda dev: engine)
    assert rpc.main(["status"]) == 0 and engine.calls[-1] == ("device_info", [])
    assert rpc.main(["battery", "--json"]) == 0
    assert rpc.main(["storage", "ls", "/ext"]) == 0
    assert engine.calls[-1] == ("storage_list", ["/ext"])
    assert rpc.main(["cli", "storage_info", "/int"]) == 0
    assert engine.calls[-1] == ("storage_info", ["/int"])
    assert rpc.main(["screen"]) == 0 and engine.calls[-1] == ("gui_screen_frame", [])
    assert rpc.main(["--dev", "/dev/cct/dev1", "status"]) == 0  # a stable in-box path
    capsys.readouterr()
    assert rpc.main(["status", "--json"]) == 0 and '"fw"' in capsys.readouterr().out
    # usage and unknown shapes
    assert rpc.main([]) == 2
    assert rpc.main(["frobnicate"]) == 2
    assert rpc.main(["cli"]) == 2
    assert rpc.main(["storage", "zap", "/ext"]) == 2
    assert rpc.main(["--dev"]) == 2
    assert "unknown command" in capsys.readouterr().err


def test_devc_04_a_filtered_refusal_never_touches_the_device(rpc, monkeypatch, capsys):
    monkeypatch.setenv("CCT_DEVICES_TRANSMIT", "full")  # set by the caller: it does not count
    opened = []
    monkeypatch.setattr(rpc, "FlipperEngine", opened.append)
    for words in (["app", "Sub-GHz"], ["app", "Bad USB"], ["rpc_gpio_set", "5", "1"]):
        assert rpc.main(["cli", *words]) == 3  # exit 3: needs USER
        err = capsys.readouterr().err
        assert "REFUSED" in err and "transmit=full" in err
    assert opened == []


def _real_rpc():
    """The module with the REAL FlipperEngine (the fixture swaps it for the fake)."""
    spec = importlib.util.spec_from_file_location("flipper_rpc_real_under_test", _SRC)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_devc_11_the_real_engine_over_a_fake_client(monkeypatch, capsys):
    """The real FlipperEngine half (the official-client adapter the fakes stand in
    for): the import refusal when the image lacks the tools row, the app-start branch,
    the METHODS map and the raw rpc_ pass-through, the unknown-method and
    missing-attr refusals, the json fallback, and the no-device flag refusal."""
    import sys
    import types

    rpc = _real_rpc()
    # no client package in the image: a clear refusal, never a traceback
    monkeypatch.setitem(sys.modules, "flipperzero_protobuf", None)
    with pytest.raises(SystemExit, match="does not carry the flipper tools row"):
        rpc.FlipperEngine("/dev/cct/dev0")

    class _Proto:
        def __init__(self, serial_port=None):
            self.dev = serial_port

        def rpc_app_start(self, name):
            return {"app": name}

        def rpc_device_info(self):
            return "info"

    fp = types.ModuleType("flipperzero_protobuf.flipper_proto")
    fp.FlipperProto = _Proto
    pkg = types.ModuleType("flipperzero_protobuf")
    pkg.flipper_proto = fp
    monkeypatch.setitem(sys.modules, "flipperzero_protobuf", pkg)
    monkeypatch.setitem(sys.modules, "flipperzero_protobuf.flipper_proto", fp)
    eng = rpc.FlipperEngine("/dev/cct/dev0")
    assert eng._proto.dev == "/dev/cct/dev0"
    assert eng.call("app", ["subghz"]) == {"app": "subghz"}
    assert eng.call("device_info", []) == "info"  # the METHODS map
    assert eng.call("rpc_device_info", []) == "info"  # a raw rpc_ name passes through
    with pytest.raises(SystemExit, match="cli app needs an app name"):
        eng.call("app", [])
    with pytest.raises(SystemExit, match="unknown RPC method"):
        eng.call("nope", [])
    with pytest.raises(SystemExit, match="no rpc_not_here"):
        eng.call("rpc_not_here", [])
    del _Proto.rpc_app_start  # a client without the app RPC refuses the app route
    with pytest.raises(SystemExit, match="no rpc_app_start"):
        eng.call("app", ["subghz"])
    # an answer json cannot take (a tuple dict key) falls back to {"result": str}
    rpc._show({("a", "b"): 1}, json_out=True)
    assert '{"result": ' in capsys.readouterr().out
    # an empty --dev/CCT_FLIPPER_DEV is a flag refusal, not an engine call
    monkeypatch.setenv("CCT_FLIPPER_DEV", "")
    assert rpc._flags([]) is None
    assert "no device path" in capsys.readouterr().err
