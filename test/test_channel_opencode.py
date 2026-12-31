"""The opencode channel against a scriptable fake of the `opencode --port` API.

Shapes and the auth scheme are the ones measured on a live opencode 1.19.6 TUI; the live run is the
conformance rig's opencode harness (deep). What these pin: loopback only, the password never in the
URL, NotWritten vs WriteUnknown at every step of a send, state from the right endpoint, the grace
window after a submit, approvals and their answers, pushed transitions.
"""

import os
import threading
import time

import pytest
from opencode_fake_api import FakeOpencode

from cct import channels
from cct.channels import (
    ChannelError,
    DeadMemory,
    Endpoint,
    NotWrittenError,
    WriteUnknownError,
)
from cct.channels.opencode import GRACE_S, OpencodeChannel


@pytest.fixture
def api():
    a = FakeOpencode()
    yield a
    a.stop()


def _secret(tmp_path, text="s3cret\n"):
    p = tmp_path / "secret"
    p.write_text(text)
    os.chmod(p, 0o600)
    return str(p)


def _open(api, tmp_path):
    ch = OpencodeChannel()
    ch.cap = 5.0  # these tests are not about the 200 ms cap: a loaded host must not flake them
    ch.open(Endpoint("http", api.url, _secret(tmp_path)))
    return ch


def test_cho_01_open_proves_the_password_and_sends_it_as_basic_auth(api, tmp_path):
    _open(api, tmp_path)
    assert api.seen_auth and api.seen_auth[0].startswith("Basic ")
    assert "s3cret" not in api.url  # never in the URL


@pytest.mark.parametrize(
    ("ep", "why"),
    [
        (Endpoint("http", "http://192.0.2.5:4096", "x"), "loopback"),
        (Endpoint("http", "http://0.0.0.0:4096", "x"), "loopback"),
        (Endpoint("unix", "/run/x.sock", "x"), "loopback"),
        (Endpoint("http", "http://127.0.0.1", "x"), "loopback"),
    ],
)
def test_cho_02_anything_but_loopback_is_refused_before_any_connection(ep, why):
    with pytest.raises(ChannelError, match=why):
        OpencodeChannel().open(ep)


def test_cho_03_open_failures_are_channel_errors_with_a_reason(api, tmp_path):
    ch = OpencodeChannel()
    with pytest.raises(ChannelError, match="cannot read the secret"):
        ch.open(Endpoint("http", api.url, str(tmp_path / "missing")))
    with pytest.raises(ChannelError, match="empty"):
        ch.open(Endpoint("http", api.url, _secret(tmp_path, "  \n")))
    with pytest.raises(ChannelError, match="wrong password"):
        ch.open(Endpoint("http", api.url, _secret(tmp_path, "nope")))
    api.stop()
    with pytest.raises(ChannelError, match="not answering"):
        ch.open(Endpoint("http", api.url, _secret(tmp_path)))
    slow = FakeOpencode()
    slow.delay["/session/status"] = 1.0  # booting: the API is up but silent
    try:
        t0 = time.monotonic()
        with pytest.raises(ChannelError, match="not answering"):
            OpencodeChannel().open(Endpoint("http", slow.url, _secret(tmp_path)))
        assert time.monotonic() - t0 < 0.6  # the 200 ms cap, not the 1 s answer
    finally:
        slow.stop()


def test_cho_04_deliver_types_into_the_tui_prompt_and_submits(api, tmp_path):
    ch = _open(api, tmp_path)
    r = ch.deliver("hello there")
    assert r.ok and r.disposition == "submitted" and r.ack_ms >= 0
    assert api.submitted == ["hello there"] and api.prompt == ""


def test_cho_05_only_a_never_written_message_is_notwritten(api, tmp_path):
    ch = _open(api, tmp_path)
    with pytest.raises(NotWrittenError, match="mode"):
        ch.deliver("x", mode="steer")  # no steer in this API: refused before anything is sent
    api.password = "rotated"  # noqa: S105  # the server now refuses our credentials before reading the text
    with pytest.raises(NotWrittenError, match="auth refused"):
        ch.deliver("x")
    assert api.prompt == "" and api.submitted == []
    api.stop()
    with pytest.raises(NotWrittenError):  # connection refused: nothing could have been written
        ch.deliver("x")


def test_cho_06_after_the_write_started_every_failure_is_unknown_never_a_fallback(api, tmp_path):
    ch = _open(api, tmp_path)
    ch.timeout = 0.2
    api.delay["/tui/append-prompt"] = 0.6  # sent, no answer in time
    with pytest.raises(WriteUnknownError, match="append-prompt"):
        ch.deliver("a")
    api.delay.clear()
    api.fail["/tui/append-prompt"] = 500
    with pytest.raises(WriteUnknownError, match="answered 500"):
        ch.deliver("b")
    api.fail.clear()
    api.fail["/tui/submit-prompt"] = 500  # the text IS in the human's prompt box now
    with pytest.raises(WriteUnknownError, match="prompt box"):
        ch.deliver("c")
    api.fail.clear()
    api.delay["/tui/submit-prompt"] = 0.6
    with pytest.raises(WriteUnknownError, match="submit failed"):
        ch.deliver("d")


def test_cho_07_state_reads_the_right_endpoint_and_covers_the_submit_gap(api, tmp_path):
    ch = _open(api, tmp_path)
    assert ch.state().kind == "idle"
    api.status = {"ses_1": {"type": "busy"}}
    assert ch.state().kind == "busy"
    api.perms = [{"id": "per_1", "permission": "bash", "patterns": ["touch x"], "metadata": {}}]
    assert ch.state().kind == "needs_approval"  # the status still says busy: the permission wins
    api.perms, api.status = [], {}
    assert ch.state().kind == "idle"
    ch.deliver("go")  # submit returns before the turn shows in the status map
    assert ch.state().kind == "busy"
    ch._submitted = time.monotonic() - GRACE_S - 1  # the grace window has passed
    assert ch.state().kind == "idle"


def test_cho_08_a_dead_api_makes_state_raise_and_the_bounded_helper_says_unknown(api, tmp_path):
    ch = _open(api, tmp_path)
    api.delay["/permission"] = 1.0
    dead = DeadMemory()
    t0 = time.monotonic()
    assert channels.timed_state(ch, dead, "k", timeout=0.2).kind == "unknown"
    assert time.monotonic() - t0 < 0.6 and dead.dead("k")


def test_cho_09_approvals_are_normalised_and_answers_map_to_opencode_replies(api, tmp_path):
    ch = _open(api, tmp_path)
    api.perms = [
        {
            "id": "per_1",
            "permission": "bash",
            "patterns": ["touch *"],
            "metadata": {"command": "touch x"},
        },
        {"id": "per_2", "permission": "edit", "patterns": ["a.py", "b.py"]},
    ]
    got = ch.approvals()
    assert [(a.id, a.tool, a.command) for a in got] == [
        ("per_1", "bash", "touch x"),
        ("per_2", "edit", "a.py b.py"),
    ]
    for decision, reply in (("allow", "once"), ("allow_session", "always"), ("deny", "reject")):
        ch.answer("per_1", decision)
        assert api.replies[-1] == ("per_1", reply)
    with pytest.raises(ChannelError, match="unknown decision"):
        ch.answer("per_1", "maybe")
    assert ch.approvals() == []


def test_cho_10_interrupt_aborts_each_busy_session_and_cursor_names_the_newest(api, tmp_path):
    ch = _open(api, tmp_path)
    api.status = {"ses_1": {"type": "busy"}, "ses_2": {"type": "busy"}}
    ch.interrupt()
    assert sorted(api.aborted) == ["ses_1", "ses_2"]
    ch.interrupt()  # nothing running: no calls, no error
    assert len(api.aborted) == 2
    assert (ch.cursor().store, ch.cursor().position) == ("opencode.db", "ses_1")
    api.sessions = []
    assert ch.cursor().position == ""


def test_cho_11_the_event_stream_pushes_each_transition_once(api, tmp_path):
    api.events = [
        {"type": "server.heartbeat"},
        {"type": "session.status"},
        {"type": "session.status"},
    ]
    ch = _open(api, tmp_path)
    api.status = {"ses_1": {"type": "busy"}}
    heard: list[str] = []
    done = threading.Event()

    def cb(s):
        heard.append(s.kind)
        done.set()

    ch.subscribe(cb)
    ch.subscribe(lambda s: None)  # a second subscriber must not start a second reader
    assert done.wait(3), "no event reached the subscriber"
    time.sleep(0.3)  # let the reader consume the repeat, the unparseable line and the rest
    assert heard == ["busy"]  # heartbeat, a repeated state and the unparseable line: nothing more
    reader = ch._thread
    ch.close()
    ch.close()
    reader.join(3)
    assert not reader.is_alive(), "close() did not wake the SSE reader"


def test_cho_12_a_state_failure_inside_the_reader_is_swallowed_and_a_dead_stream_ends(
    api, tmp_path
):
    api.events = [{"type": "session.idle"}]
    ch = _open(api, tmp_path)
    api.delay["/permission"] = 0.5
    ch.timeout = 0.1
    heard = []
    ch.subscribe(heard.append)
    time.sleep(0.4)
    assert heard == []  # state() raised inside the reader: no callback, no crash
    api.stop()  # the stream dies; the thread ends quietly
    ch.close()


def test_cho_13_the_adapter_registers_under_its_name_and_opens_through_the_fallback_rules(
    api, tmp_path
):
    got, why = channels.open_channel(
        "opencode-tui", Endpoint("http", api.url, _secret(tmp_path)), DeadMemory()
    )
    assert isinstance(got, OpencodeChannel) and why == ""
    api.stop()
    dead = DeadMemory()
    got, why = channels.open_channel(
        "opencode-tui", Endpoint("http", api.url, _secret(tmp_path)), dead
    )
    assert got is None and "not answering" in why and dead.dead(f"opencode-tui@{api.url}")


def test_cho_14_a_closed_event_stream_ends_the_reader_quietly(api, tmp_path):
    ch = _open(api, tmp_path)
    api.raw["/session"] = b"<html>proxy error</html>"
    with pytest.raises(ChannelError, match="not a list"):  # no longer read as an empty list
        ch.cursor()
    api.close_stream = True
    api.events = [{"type": "session.idle"}]
    t = threading.Thread(target=ch._events)
    t.start()
    t.join(3)
    assert not t.is_alive()  # the stream closed under it: the loop ended, no exception
    api.stop()
    ch._port = 1  # nothing listens: the reader returns instead of raising
    ch._events()
    ch._stop.set()
    api2 = FakeOpencode()
    try:
        ch._port = api2.port
        ch._events()  # a stop request seen on the first line ends the loop
    finally:
        api2.stop()


def test_cho_15_a_permission_event_is_pushed_without_waiting_for_the_listing(api, tmp_path):
    api.events = [{"type": "permission.asked"}]  # /permission is still empty: measured race
    ch = _open(api, tmp_path)
    heard: list[str] = []
    got = threading.Event()
    ch.subscribe(lambda s: heard.append(s.kind) or got.set())
    assert got.wait(3), "no permission event reached the subscriber"
    assert heard == ["needs_approval"]
    ch.close()


def test_cho_16_an_error_answer_is_never_read_as_idle(api, tmp_path):
    """A 500, a proxy page or a 401 JSON body must raise (timed_state: unknown), not read idle."""
    ch = _open(api, tmp_path)
    for path in ("/permission", "/session/status"):
        api.fail[path] = 500
        with pytest.raises(ChannelError, match="answered 500"):
            ch.state()
        api.fail.clear()
        api.raw[path] = b"<html>proxy error</html>"  # a 200 that is not JSON
        with pytest.raises(ChannelError, match="not a"):
            ch.state()
        api.raw.clear()
    api.fail["/permission"] = 401  # a JSON error body must not read as a permission list
    with pytest.raises(ChannelError, match="answered 401"):
        ch.state()
    dead = DeadMemory()
    assert channels.timed_state(ch, dead, "k").kind == "unknown"
    api.fail.clear()
    api.raw["/session/status"] = b"[]"  # JSON of the wrong shape
    with pytest.raises(ChannelError, match="not a dict"):
        ch.state()


def test_cho_17_every_other_read_checks_the_status_too(api, tmp_path):
    ch = _open(api, tmp_path)
    api.status = {"ses_1": {"type": "busy"}}
    for path, call in (
        ("/session/status", ch.interrupt),
        ("/permission", ch.approvals),
        ("/session", ch.cursor),
    ):
        api.fail[path] = 500
        with pytest.raises(ChannelError, match="answered 500"):
            call()
        api.fail.clear()
    api.fail["/session/ses_1/abort"] = 500
    with pytest.raises(ChannelError, match="answered 500"):
        ch.interrupt()
    api.fail.clear()
    api.fail["/permission/per_1/reply"] = 500
    with pytest.raises(ChannelError, match="answered 500"):
        ch.answer("per_1", "allow")


def test_cho_18_unknown_paths_are_404_and_close_without_a_reader_is_quiet(api, tmp_path):
    ch = _open(api, tmp_path)
    with pytest.raises(ChannelError, match="answered 404"):
        ch._read("GET", "/nope", dict)
    with pytest.raises(ChannelError, match="answered 404"):
        ch._read("POST", "/nope", dict, body={})
    ch.close()  # never subscribed: nothing to wake


def test_cho_19_a_slow_answer_is_asked_again_and_a_dead_one_gives_up_quietly(
    api, tmp_path, monkeypatch
):
    """The retry branch of _on_event, forced without timing: state() raises once, then answers."""
    from cct.channels import State, opencode

    ch = _open(api, tmp_path)
    naps: list[float] = []
    monkeypatch.setattr(opencode.time, "sleep", naps.append)  # no real waiting, no clock
    answers = [ChannelError("slow"), State("busy")]
    asked = []

    def flaky(timeout=None):
        asked.append(timeout)
        a = answers.pop(0)
        if isinstance(a, Exception):
            raise a
        return a

    monkeypatch.setattr(ch, "state", flaky)
    heard: list[str] = []
    ch._cbs.append(lambda s: heard.append(s.kind))
    ch._on_event(b'{"type": "session.status"}')
    assert heard == ["busy"] and len(asked) == 2 and naps == [0.1]  # one retry, then the push

    def dead(timeout=None):
        asked.append(timeout)
        raise ChannelError("down")

    asked.clear()
    naps.clear()
    monkeypatch.setattr(ch, "state", dead)
    ch._on_event(b'{"type": "session.idle"}')
    assert len(asked) == 3 and naps == [0.1] * 3  # three tries, then it gives up quietly
    assert heard == ["busy"]  # no callback for a transition it never read
