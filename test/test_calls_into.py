"""plugins/calls/into.py: the leg to another computer.

The ssh is test/calls_leg/ssh, a stand-in; the far service is a socket of this test's folder.
Made-up names; nothing leaves this folder.
"""

import asyncio
import json
import os
import select
import shutil
import signal
import socket
import struct
import subprocess
import sys
import threading
import types

import pytest

from plugins.calls import dash, into

STUB = os.path.join(os.path.dirname(os.path.abspath(__file__)), "calls_leg", "ssh")
HELLO = json.dumps({"hello": into.HELLO}).encode()


def record(data, kind=b"J"):
    return struct.pack(">cH", kind, len(data)) + data


@pytest.fixture
def box(tmp_path, monkeypatch):
    """The stand-in ssh is the only one on PATH; `far` is the socket on the other computer."""
    shutil.copy(STUB, tmp_path / "ssh")
    (tmp_path / "mode").write_text("up")
    (tmp_path / "legs").mkdir()
    monkeypatch.setenv("PATH", str(tmp_path))
    monkeypatch.setattr(into.tempfile, "tempdir", str(tmp_path / "legs"))
    return tmp_path


def serve(box, *sends):
    """A far service for one connection: it sends these records, then echoes until the end."""
    door = socket.socket(socket.AF_UNIX)
    door.bind(str(box / "far"))
    door.listen(1)

    def run():
        with door, door.accept()[0] as conn:
            for data in sends:
                conn.sendall(data)
            while data := conn.recv(4096):
                conn.sendall(data)

    threading.Thread(target=run, daemon=True).start()


def opened(box, then=None):
    """Open a leg, do `then` with it, close it -> (the leg, why it is down or then's result)."""
    leg = into.Leg("desk", str(box / "far"))

    async def go():
        try:
            reader, writer = await leg.open()
        except into.DownError as e:
            return str(e)
        got = await then(leg, reader, writer)
        writer.close()
        return got

    try:
        return leg, asyncio.run(go())
    finally:
        leg.close()
        leg.close()  # again is fine
        assert os.listdir(box / "legs") == []


def starts(box):
    return [json.loads(ln) for ln in (box / "args").read_text().splitlines()]


def test_the_list_is_read_from_the_profile_file_only(tmp_path, monkeypatch):
    profile = tmp_path / "config"
    monkeypatch.setenv(into.KEY, "other=evil:/x")
    assert into.listed(str(profile)) == {}
    profile.write_text("CCT_HOST=h\n")
    assert into.listed(str(profile)) == {}
    profile.write_text(
        f"CCT_HOST=h\n{into.KEY}=old=desk:/a\n"
        f'export {into.KEY}="a.b=desk:/run/s.sock, c=lap-2:/r/t"\n'
    )
    assert into.listed(str(profile)) == {"a.b": ("desk", "/run/s.sock"), "c": ("lap-2", "/r/t")}
    with pytest.raises(ValueError, match="cannot be read"):
        into.listed(str(tmp_path))


@pytest.mark.parametrize(
    "value",
    ["a", "a=desk", "a=desk:rel", "a=-oProxyCommand:/x", "-a=desk:/x", "a=me@desk:/x",
     "a=desk:/x:y", "a=desk:/r/../x", "a=desk:/x,a=lap:/y", "a=desk:/x y", "a=desk:/" + "x" * 100],
)  # fmt: skip
def test_a_list_with_one_bad_entry_is_refused(tmp_path, value):
    (tmp_path / "config").write_text(f"{into.KEY}={value}\n")
    with pytest.raises(ValueError, match="is not usable"):
        into.listed(str(tmp_path / "config"))


def test_a_switch_that_cannot_be_looked_at_is_there(tmp_path):
    (tmp_path / "file").touch()
    assert into.there(str(tmp_path / "file"))
    assert not into.there(str(tmp_path / "none"))
    assert into.there(str(tmp_path / "file" / "off"))  # not a folder: any error but "no such file"
    (tmp_path / "link").symlink_to("nowhere")
    assert into.there(str(tmp_path / "link"))


def test_ssh_gets_every_option_on_its_command_line():
    assert " ".join(into.argv("desk", "/l/s", "/run/far")) == (
        "ssh -N -T -n -o BatchMode=yes -o StrictHostKeyChecking=yes -o ConnectTimeout=4"
        " -o ExitOnForwardFailure=yes -o ServerAliveInterval=2 -o ServerAliveCountMax=3"
        " -o ForwardAgent=no -o ForwardX11=no -o PermitLocalCommand=no -o ControlMaster=no"
        " -o ControlPath=none -o StreamLocalBindMask=0177 -L /l/s:/run/far -- desk"
    )


def test_a_leg_is_up_with_the_hello_and_gone_with_the_close(box):
    serve(box, record(HELLO), record(b'{"app": "pressed"}'))

    async def talk(leg, reader, writer):
        folder = os.stat(leg.folder).st_mode & 0o777
        left = os.listdir(leg.folder)  # the socket is gone once it is used
        first = await reader.readexactly(3 + 18)
        writer.write(b"sound")
        writer.write_eof()  # the hang-up goes through
        return folder, left, first[3:], await reader.read()

    leg, got = opened(box, talk)
    assert got == (0o700, [], b'{"app": "pressed"}', b"sound")
    assert leg.proc.returncode == -signal.SIGKILL
    (one,) = starts(box)
    assert one["sid"] == one["pid"] == leg.proc.pid  # a group of its own
    assert one["argv"][-1] == "desk"


@pytest.mark.parametrize(("mode", "why"), [("refuse", into.AWAY), ("hang", into.AWAY)])
def test_a_computer_that_does_not_answer(box, monkeypatch, mode, why):
    monkeypatch.setattr(into, "LEG_S", 0.7)
    (box / "mode").write_text(mode)
    assert opened(box)[1] == why


@pytest.mark.parametrize(
    "first",
    [record(b'{"hello": "something else"}'), record(b"no json"), record(HELLO, b"A"), b"", None],
)
def test_ssh_that_is_up_is_not_a_call_service_that_is_up(box, monkeypatch, first):
    monkeypatch.setattr(into, "LEG_S", 2)
    if first is not None:  # None: nobody listens there
        serve(box, first)
    assert opened(box)[1] == into.SILENT


def test_without_ssh_it_says_so(box):
    os.unlink(box / "ssh")
    assert opened(box)[1] == "ssh cannot run on this computer: No such file or directory"


def test_ssh_dies_with_the_media_child(box):
    """The child is killed, so it can close nothing."""
    serve(box, record(HELLO))
    code = (
        "import sys, asyncio\n"
        f"sys.path.insert(0, {os.path.dirname(into.__file__)!r})\n"
        "import into\n"
        f"leg = into.Leg('desk', {str(box / 'far')!r})\n"
        "async def go():\n"
        "    await leg.open()\n"
        "    print(leg.proc.pid, flush=True)\n"
        "    await asyncio.sleep(60)\n"
        "asyncio.run(go())"
    )
    env = {"PATH": str(box), "TMPDIR": str(box)}
    with subprocess.Popen(
        [sys.executable, "-c", code], stdout=subprocess.PIPE, text=True, env=env
    ) as child:
        ssh = os.pidfd_open(int(child.stdout.readline()))
        child.kill()
    assert select.select([ssh], [], [], 20)[0]  # it ended
    os.close(ssh)


def test_ssh_does_not_start_for_a_child_that_is_gone(monkeypatch):
    done = []
    monkeypatch.setattr(into.os, "_exit", done.append)
    libc = type("Libc", (), {"prctl": lambda _self, *args: done.append(args)})()
    into._die_with(os.getppid(), libc)()
    assert done == [(1, signal.SIGKILL)]
    into._die_with(-1, libc)()
    assert done[1:] == [(1, signal.SIGKILL), 1]


def test_calls_off_ends_a_call_into_another_computer(tmp_path, monkeypatch):
    monkeypatch.setattr(dash.toolsock, "OFF", str(tmp_path / "ask" / "off"))
    monkeypatch.setattr(dash.oldhost, "HELD", str(tmp_path / "held"))
    ended = []

    def one():
        call = dash.Call("0" * 16, types.SimpleNamespace(poll=lambda: None), 20.0)
        call.into = "desk-session"
        monkeypatch.setattr(call, "hangup", lambda why=None: ended.append(why))
        call.tick()

    one()
    assert ended == [dash.OFF_WHY]  # no folder: nobody can say that calls are on
    (tmp_path / "ask").mkdir()
    one()
    assert len(ended) == 1
    (tmp_path / "ask" / "off").touch()
    one()
    assert ended == [dash.OFF_WHY] * 2


def test_a_far_service_that_never_says_the_end_leaves_it_open(box, monkeypatch):
    """The hang-up is not answered: whether the app's call is over, nobody knows."""
    monkeypatch.setattr(dash, "END_S", 0.2)
    door = socket.socket(socket.AF_UNIX)
    door.bind(str(box / "far"))
    door.listen(1)

    async def go():
        link = dash.Link(asyncio.Event())
        leg = types.SimpleNamespace(open=lambda: asyncio.open_unix_connection(str(box / "far")))
        opening = asyncio.ensure_future(link.open("", leg))
        conn = (await asyncio.to_thread(door.accept))[0]
        conn.sendall(record(b'{"app": "pressed"}'))
        assert await opening is None
        last = await link.close()
        conn.close()
        return last

    with door:
        last = asyncio.run(go())
    assert last == {
        "end": "the call audio service did not answer the hang-up",
        "app_error": into.MAYBE,
    }


@pytest.mark.parametrize(
    ("last", "said_no", "rc", "want"),
    [
        ({}, False, None, into.MAYBE),
        ({}, True, 3, None),  # it refused before the leg
        ({}, True, -9, into.MAYBE),
        ({"end": "hung up"}, False, 0, None),
        ({"end": "hung up", "app_error": "look"}, False, 0, "look"),
    ],
)
def test_only_the_far_service_can_say_the_end(last, said_no, rc, want):
    call = dash.Call("0" * 16, types.SimpleNamespace(returncode=rc), 20.0)
    call.last, call.said_no = last, said_no
    assert call.app_error() == ({"app_error": last["app_error"]} if "app_error" in last else {})
    call.into = "desk-session"
    assert call.app_error().get("app_error") == want


# ---- what the page is told


def test_the_page_is_told_the_names_only_and_a_bad_list_is_not_none(tmp_path, monkeypatch):
    profile = tmp_path / "profile"
    monkeypatch.setenv("CCT_PROFILE", str(profile))
    app = types.SimpleNamespace(CALL_AGENT="call-master")
    assert dash._sessions(app) == {}
    profile.write_text(f"{into.KEY}=desk=box:/s/a.sock,call-master=box:/s/b.sock\n")
    assert dash._sessions(app) == {"into": ["desk"]}
    profile.write_text(f"{into.KEY}=call-master=box:/s/b.sock\n")
    assert dash._sessions(app) == {}
    profile.write_text(f"{into.KEY}=desk\n")
    assert dash._sessions(app) == {"into_bad": True}


def test_a_far_call_whose_end_nobody_said_is_flagged(monkeypatch):
    call = dash.Call("0" * 16, types.SimpleNamespace(returncode=0), 20.0)
    call.last = {"end": "hung up", "app_error": "look"}
    assert "maybe" not in call.told()  # a call here: its bar says its own words
    call.into = "desk"
    assert call.told() == {"app_error": "look", "maybe": True}
    call.last, call.said_no = {"end": "hung up"}, True
    assert call.told() == {}


# ---- a page that takes its call up again


def far_call(monkeypatch, tmp_path, **more):
    """A call into `desk` that is up, and the request of the page that lost it."""
    profile = tmp_path / "profile"
    profile.write_text(f"{into.KEY}=desk=box:/s/a.sock\n")
    monkeypatch.setenv("CCT_PROFILE", str(profile))
    monkeypatch.setattr(dash, "_into_off", lambda: False)
    monkeypatch.setattr(dash, "log_call", lambda **_row: True)
    call = dash.Call("0" * 16, types.SimpleNamespace(returncode=None), 20.0)
    call.into, call.peer, call.rejoin, call.up = "desk", "phone", "k" * 32, True
    call.reoffer = lambda _offer: {"ok": True, "sdp": "v=0", "n": call.n + 1}
    for name, value in more.items():
        setattr(call, name, value)
    monkeypatch.setitem(dash._CUR, "call", call)
    app = types.SimpleNamespace(browser_like=lambda _headers: True)
    h = types.SimpleNamespace(headers={"X-Cct-Peer": "phone"}, client_address=("127.0.0.1", 1))
    return call, app, h, {"target": "desk", "call_id": call.id, "rejoin": "k" * 32, "sdp": "v=0"}


def test_the_key_takes_the_call_up_and_is_new_each_time(monkeypatch, tmp_path):
    call, app, h, body = far_call(monkeypatch, tmp_path)
    status, got = dash._rejoin(app, h, body, False)
    assert (status, got["n"], call.n) == (200, 2, 2)
    assert got["rejoin"] == call.rejoin != body["rejoin"]


def test_the_key_the_page_holds_stays_good_until_the_new_one_was_heard_of(monkeypatch, tmp_path):
    call, app, h, body = far_call(monkeypatch, tmp_path)
    monkeypatch.setattr(dash, "REJOIN_GAP_S", 0)
    assert dash._rejoin(app, h, body, False)[0] == 200  # the answer is thrown away
    status, got = dash._rejoin(app, h, body, False)
    assert (status, got["n"]) == (200, 3)
    assert dash.ping(app, h, {"call_id": call.id, "n": 3})[0] == 200
    assert dash._rejoin(app, h, body, False)[0] == 409


def test_a_late_reply_is_not_the_next_tries(monkeypatch):
    call = dash.Call(
        "2" * 16,
        types.SimpleNamespace(
            stdin=types.SimpleNamespace(write=lambda _: None, flush=lambda: None)
        ),
        20.0,
    )
    monkeypatch.setattr(dash, "REJOIN_S", 0.05)
    assert call.reoffer({"sdp": "v=0"})["ok"] is False  # no reply in time
    call.lines.put(json.dumps({"ok": True, "n": 2, "sdp": "old"}))  # it comes now
    call.lines.put(json.dumps({"ok": True, "n": 3, "sdp": "new"}))
    assert call.reoffer({"sdp": "v=0"})["sdp"] == "new"


def test_a_wrong_key_takes_nothing_up(monkeypatch, tmp_path):
    call, app, h, body = far_call(monkeypatch, tmp_path)
    assert dash._rejoin(app, h, {**body, "rejoin": "x" * 32}, False)[0] == 409
    assert call.n == 1


def test_another_device_takes_nothing_up(monkeypatch, tmp_path):
    call, app, h, body = far_call(monkeypatch, tmp_path, peer="another")
    assert dash._rejoin(app, h, body, False)[0] == 409
    assert call.n == 1


def test_a_held_call_is_not_taken_up(monkeypatch, tmp_path):
    asked = []
    call, app, h, body = far_call(
        monkeypatch, tmp_path, held="the sound stopped", reoffer=asked.append
    )
    assert dash._rejoin(app, h, body, False)[0] == 409
    assert (call.n, asked) == (1, [])  # the child is not even asked


def test_an_older_connection_does_not_keep_the_call(monkeypatch, tmp_path):
    call, app, h, _ = far_call(monkeypatch, tmp_path, n=2, last_ping=0.0)
    status, got = dash.ping(app, h, {"call_id": call.id, "n": 1})
    assert (status, got["moved"], call.last_ping) == (409, True, 0.0)


def test_a_call_that_was_up_did_start(monkeypatch):
    old = dash.Call("1" * 16, types.SimpleNamespace(returncode=0), 20.0)
    old.into, old.why, old.up, old.last = "desk", "the page went away", True, {"end": "x"}
    monkeypatch.setitem(dash._CUR, "last", old)
    assert dash._ended({"call_id": old.id})["case"] == "ended"
    old.up = False
    assert dash._ended({"call_id": old.id})["case"] == "failed"


def test_only_a_whole_offer_line_is_an_offer():
    line = json.dumps({"op": "offer", "type": "offer", "sdp": "v=0", "n": 2})
    assert dash._offer_line(line + "\n")["n"] == 2
    assert dash._offer_line(line) is None
    assert dash._offer_line('{"op": "hang up"}\n') is None
