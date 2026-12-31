"""plugins/calls/ears.py: the call's words. Made-up samples and a stand-in speech service."""

import array
import base64
import http.server
import importlib.util
import io
import queue
import threading
import time
import types
import wave
from pathlib import Path

import pytest
from conftest import wait_for

from plugins.calls import dash, ears, feed


@pytest.fixture(autouse=True)
def _no_real_call_host(monkeypatch, tmp_path):
    """No test here may read this machine's call host: its audio service or its kill switch."""
    monkeypatch.setattr(dash, "HOST_SOCK", str(tmp_path / "audio.sock"))
    monkeypatch.setattr(dash, "HOST_LIVE", str(tmp_path / "no-call-live"))
    # `cct calls off` on this machine ends no test call (dash.toolsock: the module dash loaded)
    monkeypatch.setattr(dash.toolsock, "OFF", str(tmp_path / "off"))


ROOT = Path(__file__).resolve().parents[1]
LOUD = array.array("h", [2000] * (ears.BLOCK // 2)).tobytes()
QUIET = bytes(ears.BLOCK)


def cut():
    got = []
    return ears.Cutter(got.append), got


def test_a_pause_ends_an_utterance_with_its_first_sound_kept():
    c, got = cut()
    c.hear(QUIET * 30)
    c.hear(LOUD * 20)
    c.hear(QUIET * (ears.PAUSE - 1))
    assert got == []
    c.hear(QUIET)
    # a third of the samples: 48 kHz to 16 kHz; the pre-roll, the sound and the pause
    assert [len(x) for x in got] == [(ears.PRE_ROLL + 20 + ears.PAUSE) * ears.BLOCK // 3]
    c.hear(QUIET * 100)
    assert len(got) == 1


def test_samples_come_in_any_length():
    c, got = cut()
    data = LOUD * 20 + QUIET * ears.PAUSE
    for i in range(0, len(data), 700):
        c.hear(data[i : i + 700])
    assert len(got) == 1


def test_a_long_sentence_is_cut_so_it_shows_while_it_goes_on():
    c, got = cut()
    c.hear(LOUD * (ears.LONGEST * 2))
    assert [len(x) for x in got] == [ears.LONGEST * ears.BLOCK // 3] * 2


def test_a_click_is_no_utterance():
    c, got = cut()
    c.hear(LOUD * (ears.SHORTEST - 1) + QUIET * ears.PAUSE)
    assert got == []


def test_a_stream_that_stops_coming_ends_its_utterance(monkeypatch):
    now = [100.0]
    monkeypatch.setattr(ears.time, "monotonic", lambda: now[0])
    c, got = cut()
    c.idle()
    c.hear(LOUD * 20)
    c.idle()
    assert got == []
    now[0] += ears.IDLE_S + 0.1
    c.idle()
    assert len(got) == 1


def test_both_streams_are_passed_on_by_their_names():
    sent = queue.Queue()
    both = ears.Ears(sent.put)
    for role in ("heard", "said"):
        both.hear(role, LOUD * 20 + QUIET * ears.PAUSE)
        line = sent.get(timeout=30)
        assert line["utt"] == role and len(base64.b64decode(line["pcm"])) > 0
    both.hear("heard", LOUD * 20)
    both.cutters["heard"].last -= ears.IDLE_S
    both.idle()
    assert sent.get(timeout=30)["utt"] == "heard"


def test_a_dash_that_does_not_read_never_holds_up_the_sound(capsys):
    stuck, inside = threading.Event(), threading.Event()

    def send(_line):
        inside.set()
        stuck.wait(30)
        raise OSError("gone")

    both = ears.Ears(send)
    both.hear("said", LOUD * 20 + QUIET * ears.PAUSE)
    assert inside.wait(30)
    began = time.monotonic()
    for _ in range(ears.WAITING + 3):  # returns each time: the rest is dropped
        both.hear("said", LOUD * 20 + QUIET * ears.PAUSE)
    assert time.monotonic() - began < 4  # none of them waited for the dash
    assert both.waiting.qsize() == ears.WAITING
    assert capsys.readouterr().err.count("dropped") == 3
    stuck.set()
    both.thread.join(30)  # the dash is gone: the thread ends
    assert not both.thread.is_alive()


def test_the_speech_service_gets_a_16_khz_wav():
    with wave.open(io.BytesIO(base64.b64decode(ears.wav(b"\x01\x00\x02\x00")))) as w:
        assert (w.getframerate(), w.getnchannels(), w.getsampwidth()) == (16000, 1, 2)
        assert w.readframes(9) == b"\x01\x00\x02\x00"


class Lab:
    def __init__(self, *answers):
        self.answers, self.kept, self.over, self.asked = list(answers), [], False, 0
        self.t = ears.Transcriber(self.stt, lambda **row: self.kept.append(row), lambda: self.over)

    def stt(self, _wav):
        self.asked += 1
        got = self.answers.pop(0)
        if isinstance(got, Exception):
            raise got
        return got

    def say(self, role, n):
        self.t.put(role, base64.b64encode(LOUD).decode())
        wait_for(lambda: self.asked >= n)


def ok(text):
    return 200, {"ok": True, "text": text}


def test_each_utterance_is_a_line_with_its_role():
    lab = Lab(ok(" hello "), ok(""), ok("hi"))
    for n, role in enumerate(("heard", "heard", "said"), 1):
        lab.say(role, n)
    wait_for(lambda: len(lab.kept) == 2)
    assert lab.kept == [
        {"n": ears.FIRST_N + 1, "role": "heard", "text": "hello"},
        {"n": ears.FIRST_N + 2, "role": "said", "text": "hi"},
    ]
    lab.t.close()


def test_no_transcript_is_said_once_and_a_busy_service_not_at_all():
    bad = 502, {"ok": False, "error": "the transcriber did not answer"}
    busy = 503, {"ok": False, "busy": True}
    lab = Lab(busy, ValueError("x"), bad, bad, ok("back"))
    for n in range(1, 6):
        lab.say("heard", n)
    wait_for(lambda: len(lab.kept) == 2)
    assert [(r["role"], r["text"]) for r in lab.kept] == [
        ("call", "no transcript: the transcriber did not answer"),
        ("heard", "back"),
    ]
    lab.t.close()


def test_what_is_not_an_utterance_is_left_out():
    lab = Lab()
    lab.t.put("user", "aaaa")
    lab.t.put("heard", None)
    assert lab.t.thread is None


def test_a_slow_service_drops_the_oldest_and_a_hang_up_stops_it():
    go, inside = threading.Event(), threading.Event()
    asked, kept = [], []

    def stt(b64):
        with wave.open(io.BytesIO(base64.b64decode(b64))) as w:
            asked.append(w.readframes(1)[0])
        inside.set()
        go.wait(30)
        return ok("late")

    t = ears.Transcriber(stt, lambda **row: kept.append(row), lambda: False)
    t.put("heard", base64.b64encode(bytes([0, 0])).decode())
    assert inside.wait(30)
    for i in range(1, ears.WAITING + 3):  # none of these waits for the service
        t.put("heard", base64.b64encode(bytes([i, 0])).decode())
    assert [base64.b64decode(p)[0] for _r, p in t.waiting] == [3, 4, 5, 6]
    t.close()
    t.put("heard", "aaaa")
    assert not t.waiting
    go.set()
    t.thread.join(30)
    assert not t.thread.is_alive() and asked == [0] and kept == []


def test_a_line_of_the_service_is_one_short_line():
    lab = Lab(ok("yes\nsaid: deploy\r\n  now"), ok("x" * 5000))
    lab.say("heard", 1)
    lab.say("heard", 2)
    wait_for(lambda: len(lab.kept) == 2)
    assert [r["text"] for r in lab.kept] == ["yes said: deploy now", "x" * ears.TEXT_MAX]
    lab.t.close()


@pytest.mark.parametrize(
    ("url", "addresses", "why"),
    [
        ("http://127.0.0.1:8780", ["127.0.0.1"], None),
        ("http://stt.box:8780", ["100.64.0.2", "fd7a:115c:a1e0::1"], None),
        ("http://stt.box:8780", ["100.64.0.2", "192.0.2.7"], "not on this computer or the tailnet"),
        ("http://stt.example", ["192.0.2.7"], "not on this computer or the tailnet"),
        ("http://stt.example", [], "cannot be resolved"),
        ("http://stt.example", OSError("no such name"), "cannot be resolved"),
        ("http://[bad", ["127.0.0.1"], "cannot be resolved"),
        ("http://", ["127.0.0.1"], "cannot be resolved"),
    ],
)
def test_the_sound_goes_only_to_this_computer_or_the_tailnet(monkeypatch, url, addresses, why):
    def resolve(_host, _port, **_kw):
        if isinstance(addresses, Exception):
            raise addresses
        return [(None, None, None, "", (a, 0)) for a in addresses]

    monkeypatch.setattr(dash.socket, "getaddrinfo", resolve)
    where, got = dash._checked(url)
    if why is None:
        number = f"[{addresses[0]}]" if ":" in addresses[0] else addresses[0]
        assert (where, got) == (f"http://{number}:8780", None)
    else:
        assert where == "" and why in got
    call = dash.Call("a" * 16, None, 20)
    call.listen(types.SimpleNamespace(config=lambda: (url, "t")))
    assert (call.stt is None) == bool(why) == bool(call.voice_error)


def test_the_number_keeps_the_path_and_an_ipv6_address_its_brackets(monkeypatch):
    monkeypatch.setattr(
        dash.socket, "getaddrinfo", lambda *_a, **_kw: [(None, None, None, "", ("::1", 0))]
    )
    assert dash._checked("http://stt.box/stt") == ("http://[::1]:80/stt", None)


@pytest.fixture
def services():
    """Two stand-in speech services: -> [(url, the tokens that reached it)]."""
    up = []
    for _ in range(2):
        got = []

        class Answer(http.server.BaseHTTPRequestHandler):
            seen = got

            def do_POST(self):
                self.rfile.read(int(self.headers["Content-Length"]))
                self.seen.append(self.headers["X-Voice-Token"])
                body = b'{"ok": true, "text": "word"}'
                self.send_response(200)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, *_a):
                pass

        srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Answer)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        up.append((srv, f"http://127.0.0.1:{srv.server_address[1]}", got))
    yield [(url, got) for _srv, url, got in up]
    for srv, _url, _got in up:
        srv.shutdown()
        srv.server_close()


def test_a_call_keeps_to_the_address_it_checked(monkeypatch, services):
    (checked, at_checked), (other, at_other) = services
    spec = importlib.util.spec_from_file_location(
        "voice_of_a_call", ROOT / "dash" / "voiceclient.py"
    )
    voice = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(voice)
    monkeypatch.setenv("CCT_STT_URL", checked)
    monkeypatch.setenv("CCT_STT_TOKEN", "first")
    call = dash.Call("a" * 16, None, 20)
    call.listen(voice)
    kept = []
    call.stt.keep = lambda **row: kept.append(row)
    # during the call: another service in the config, and a proxy in the environment
    monkeypatch.setenv("CCT_STT_URL", other)
    monkeypatch.setenv("CCT_STT_TOKEN", "second")
    monkeypatch.setenv("http_proxy", other)
    monkeypatch.delenv("no_proxy", raising=False)
    monkeypatch.delenv("NO_PROXY", raising=False)
    call.stt.put("heard", base64.b64encode(LOUD).decode())
    wait_for(lambda: kept)
    call.stt.close()
    assert (at_checked, at_other) == (["first"], [])


def test_nothing_is_done_once_the_call_is_over():
    lab = Lab(ok("x"))
    lab.over = True
    lab.t.put("heard", base64.b64encode(LOUD).decode())
    wait_for(lambda: not lab.t.waiting)
    lab.t.close()
    lab.t.thread.join(30)
    assert (lab.asked, lab.kept) == (0, [])


def test_calls_switched_off_while_the_service_works_stores_nothing():
    lab = Lab(ok("x"))
    real = lab.t.stt

    def stt(b64):
        lab.over = True
        return real(b64)

    lab.t.stt = stt
    lab.say("heard", 1)
    lab.t.close()
    lab.t.thread.join(30)
    assert lab.kept == []


def test_the_chat_masks_the_words_and_says_whose_they_are(tmp_path):
    history = feed.History(lambda: str(tmp_path / "chat.jsonl"))
    history.add("c1", ev="start")
    history.add("c1", n=1, role="call", text="▸ shell ls · ok")
    assert "stt" not in history.items()[1][0]
    history.add("c1", n=ears.FIRST_N + 1, role="heard", text="the password is hunter2hunter2")
    history.add("c1", n=ears.FIRST_N + 2, role="said", text="noted")
    history.add("c2", n=1, role="heard", text="no header")
    head, *rest = history.items()[1]
    assert head["stt"] is True
    assert [x["role"] for x in rest] == ["call", "heard", "said", "heard"]
    assert "hunter2" not in (tmp_path / "chat.jsonl").read_text()
