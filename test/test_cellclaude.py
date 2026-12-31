"""The claude proxy of a cell (plugin cellclaude): what passes, what it costs, where the key goes.

A real unix socket and a FAKE vendor. A guard fails any test that connects to an IP address, so
nothing can reach the vendor. No real key, no real engine, no real unit.
"""

import http.client
import json
import os
import shutil
import socket
import stat
import tempfile
import threading
import time

import pytest

from cct import cli, egressbroker, isolation, orgs, plugins
from cct.config import Config
from cct.errors import CctError

pytest.importorskip("plugins.cellclaude")  # a public export may leave the plugin out

from plugins import cellclaude
from plugins.cellclaude import money, proxy, unit, vet

KEY = "FAKE-host-side-key-0123456789"
MODEL = "claude-opus-5-6"
HOST = proxy.IN_BOX
USAGE = {"input_tokens": 100, "output_tokens": 10}


@pytest.fixture(autouse=True)
def no_network(monkeypatch):
    real = socket.socket.connect

    def guard(self, addr):
        assert self.family == socket.AF_UNIX, f"network connect from a proxy test: {addr!r}"
        return real(self, addr)

    monkeypatch.setattr(socket.socket, "connect", guard)


def _cfg(tmp_path, **env):
    home = tmp_path / "home"
    home.mkdir(exist_ok=True)
    return Config.from_env(
        {"HOME": str(home), "PATH": "/usr/bin:/bin", "CCT_TEST_MODE": "1", **env}
    )


def _req(**more):
    return {
        "model": MODEL,
        "max_tokens": 100,
        "messages": [{"role": "user", "content": "hi"}],
        **more,
    }


def _raw(**more):
    return json.dumps(_req(**more)).encode()


def _user(*blocks):
    return {"messages": [{"role": "user", "content": list(blocks)}]}


# ── vet: what a request may say ──────────────────────────────────────────────

PNG = {"type": "base64", "media_type": "image/png", "data": "iVBORw0K"}
PDF = {"type": "base64", "media_type": "application/pdf", "data": "JVBERi0="}
IMAGE = {"type": "image", "source": PNG}
CACHE = {"type": "ephemeral", "ttl": "1h"}
URL = {"type": "url", "url": "https://x.example/?q=secret"}

FULL = _req(
    system=[{"type": "text", "text": "s", "cache_control": CACHE}],
    messages=[
        {"role": "user", "content": [{"type": "text", "text": "a", "citations": None}, IMAGE]},
        {"role": "system", "content": "reminder"},
        {"role": "system", "content": [{"type": "text", "text": "r"}]},
        {
            "role": "assistant",
            "content": [
                {"type": "thinking", "thinking": "t", "signature": "s"},
                {"type": "redacted_thinking", "data": "d"},
                {
                    "type": "text",
                    "text": "c",
                    "citations": [
                        {
                            "type": "char_location",
                            "cited_text": "x",
                            "document_index": 0,
                            "document_title": None,
                            "start_char_index": 0,
                            "end_char_index": 1,
                        }
                    ],
                },
                {
                    "type": "tool_use",
                    "id": "1",
                    "name": "Fetch",
                    "caller": {"type": "direct"},
                    # the cell's own data: it only LOOKS like something the vendor would fetch
                    "input": {"type": "image", "source": URL, "mcp_servers": [URL]},
                },
            ],
        },
        {
            "role": "user",
            "content": [
                {
                    "type": "tool_result",
                    "tool_use_id": "1",
                    "is_error": False,
                    "content": [{"type": "text", "text": "ok"}, IMAGE],
                },
                {"type": "tool_result", "tool_use_id": "2", "content": "ok"},
                {
                    "type": "document",
                    "title": "t",
                    "context": None,
                    "citations": {"enabled": True},
                    "source": {"type": "text", "media_type": "text/plain", "data": "d"},
                },
                {"type": "document", "source": {"type": "content", "content": "d"}},
                {"type": "document", "source": {"type": "content", "content": [IMAGE]}},
            ],
        },
    ],
    tools=[
        {
            "name": "Bash",
            "description": "d",
            "input_schema": {"type": "object"},
            "cache_control": {"type": "ephemeral"},
            "strict": True,
            "eager_input_streaming": None,
        },
        {"type": None, "name": "n", "input_schema": {}, "allowed_callers": ["direct"]},
        {"type": "custom", "name": "c", "input_schema": {}, "input_examples": [{}]},
        {"type": "bash_20250124", "name": "bash"},
        {"type": "text_editor_20250728", "name": "e", "max_characters": 9},
        {"type": "memory_20250818", "name": "memory"},
    ],
    tool_choice={"type": "auto", "disable_parallel_tool_use": False},
    thinking={"type": "adaptive", "display": "omitted"},
    output_config={
        "effort": "high",
        "format": {"type": "json_schema", "schema": {}},
    },
    metadata={"user_id": "u"},
    stop_sequences=["x"],
    stream=True,
    temperature=1,
    top_p=0.5,
    top_k=3,
    cache_control=None,
)


def test_ccl_01_what_claude_code_sends_passes_unchanged():
    got = vet.vet(json.dumps(FULL).encode())
    assert json.loads(got.body) == FULL
    assert (got.model, got.max_tokens, got.stream, got.pdf) == (MODEL, 100, True, False)
    assert got.input_tokens > 3 * vet.IMAGE_TOKENS  # each of the three images counts


@pytest.mark.parametrize(
    "field",
    [
        "container",
        "mcp_servers",
        "fallbacks",
        "speed",
        "service_tier",
        "inference_geo",
        "diagnostics",
        "context_management",
        "safeguards",
    ],
)
def test_ccl_02_a_field_with_power_at_the_vendor_is_refused_by_name(field):
    for value in (None, [], "x"):
        with pytest.raises(vet.Refused, match=f"^{field}: is not allowed in a cell$"):
            vet.vet(_raw(**{field: value}))


FILE = {"type": "file", "file_id": "f"}
BAD_BLOCKS = [
    {"type": "image", "source": URL},
    {"type": "image", "source": FILE},
    {"type": "document", "source": URL},
    {"type": "document", "source": FILE},
    {
        "type": "document",
        "source": {"type": "content", "content": [{"type": "image", "source": URL}]},
    },
    {"type": "container_upload", "file_id": "f"},
    {"type": "server_tool_use", "id": "1", "name": "web_fetch", "input": {}},
    {"type": "web_search_tool_result", "tool_use_id": "1", "content": []},
    {"type": "mcp_tool_use", "id": "1", "name": "n", "server_name": "s", "input": {}},
    {"type": "search_result", "source": "s", "title": "t", "content": []},
    {
        "type": "tool_use",
        "id": "1",
        "name": "n",
        "input": {},
        "caller": {"type": "code_execution_20260120"},
    },
    {"type": 7},
    {"text": "no type"},
    "text",
]


@pytest.mark.parametrize("block", BAD_BLOCKS)
def test_ccl_03_a_block_the_vendor_would_act_on_is_refused(block):
    with pytest.raises(vet.Refused) as e:
        vet.vet(_raw(**_user(block)))
    assert "x.example" not in str(e.value)
    nested = {"type": "tool_result", "tool_use_id": "1", "content": [block]}
    with pytest.raises(vet.Refused, match=r"^messages\[0\]\.content\[0\]\.content\[0\]"):
        vet.vet(_raw(**_user(nested)))


@pytest.mark.parametrize(
    "tool",
    [
        {"type": "web_search_20250305", "name": "web_search"},
        {"type": "web_fetch_20250910", "name": "web_fetch"},
        {"type": "code_execution_20260521", "name": "code_execution"},
        {"type": "advisor_20260301", "name": "advisor"},
        {"type": "mcp_toolset", "mcp_server_name": "s"},
        {"type": "tool_search_tool_regex", "name": "t"},
        {"type": "computer_20250124", "name": "computer"},
        {"name": "n", "input_schema": {}, "defer_loading": True},
        {"name": "n", "input_schema": {}, "allowed_callers": ["code_execution_20260120"]},
    ],
)
def test_ccl_04_only_tools_that_run_in_the_cell(tool):
    with pytest.raises(vet.Refused, match=r"^tools\[0\]"):
        vet.vet(_raw(tools=[tool]))


@pytest.mark.parametrize(
    ("more", "field"),
    [
        ({"stream": 1}, "stream"),
        ({"temperature": True}, "temperature"),
        ({"model": 5}, "model"),
        ({"messages": "x"}, "messages"),
        ({"messages": ["x"]}, r"messages\[0\]"),
        ({"messages": [{"role": "tool", "content": "x"}]}, r"messages\[0\]\.role"),
        ({"messages": [{"role": "system", "content": [IMAGE]}]}, r"messages\[0\]\.content"),
        ({"tool_choice": "auto"}, "tool_choice"),
        ({"tools": [{"name": "n", "input_schema": []}]}, r"tools\[0\]\.input_schema"),
        ({"a b\n": 1}, r"\(unprintable name\)"),
        ({"max_tokens": 0}, "max_tokens"),
        ({"max_tokens": vet.MAX_TOKENS + 1}, "max_tokens"),
        ({"max_tokens": 1.5}, "max_tokens"),
        (_user({"type": "image", "source": {**PNG, "data": "http://x"}}), "messages"),
    ],
)
def test_ccl_05_a_wrong_value_is_refused_with_its_field(more, field):
    with pytest.raises(vet.Refused, match=f"^{field}"):
        vet.vet(_raw(**more))


@pytest.mark.parametrize("gone", ["model", "messages", "max_tokens"])
def test_ccl_06_a_missing_field_is_refused_and_counting_needs_no_max_tokens(gone):
    req = _req()
    del req[gone]
    raw = json.dumps(req).encode()
    with pytest.raises(vet.Refused, match=f"^{gone}"):
        vet.vet(raw)
    if gone == "max_tokens":
        assert vet.vet(raw, count=True).max_tokens == 0


@pytest.mark.parametrize(
    ("raw", "why"),
    [
        (b'{"model":"a","model":"b"}', "twice"),
        (b'{"metadata":{"user_id":"a","user_id":"b"}}', "twice"),
        (b'{"temperature":NaN}', "NaN"),
        (b'{"temperature":-Infinity}', "NaN"),
        (_raw(temperature=1).replace(b'"temperature": 1', b'"temperature": 1e999'), "carry"),
        (_raw(metadata={"user_id": "\ud800"}), "carry"),
        (b"[" * 100_000, "too deep"),
        (b'{"a":' + b"[" * 70 + b"]" * 70 + b"}", "too deep"),
        (b"{", "not JSON"),
        (b"\xff\xfe{\x00}\x00", "not JSON"),
        (b"[]", "not a JSON object"),
    ],
)
def test_ccl_07_a_body_two_parsers_could_read_in_two_ways_is_refused(raw, why):
    with pytest.raises(vet.Refused, match=why):
        vet.vet(raw)


def test_ccl_08_the_estimate_is_high_for_text_and_flat_for_media():
    def cost(text):
        return vet.vet(_raw(messages=[{"role": "user", "content": text}])).input_tokens

    empty = cost("")
    assert cost("a" * 1000) - empty == 500
    assert cost("ß" * 1000) - empty == 2000
    big = vet.vet(_raw(**_user({"type": "image", "source": {**PNG, "data": "A" * 400_000}})))
    assert vet.IMAGE_TOKENS <= big.input_tokens < vet.IMAGE_TOKENS + 500
    assert vet.vet(_raw(**_user({"type": "document", "source": PDF}))).pdf


def test_ccl_09_betas_are_a_list_too():
    known = sorted(vet.BETAS)[:2]
    assert vet.betas([]) == ""
    assert vet.betas([f"{known[0]}, {known[1]}", known[0], " ,"]) == ",".join(known)
    with pytest.raises(vet.Refused, match="anthropic-beta: mcp-client-2026-11-21 is not"):
        vet.betas([known[0], "mcp-client-2026-11-21"])


# ── money ────────────────────────────────────────────────────────────────────


def test_ccl_10_the_worst_case_is_never_below_the_real_cost():
    for p in money.PRICES.values():
        assert max(p.fresh, p.write_5m, p.read) <= p.write_1h
        assert p.worst(2 * money.WINDOW, 5) == money.WINDOW * p.write_1h + 5 * p.out
    p = money.PRICES[MODEL]
    use = {"fresh": 1, "write": 10, "write_5m": 4, "read": 100, "out": 3}
    assert p.real(use) == 4_000 + 4 * 5_000 + 6 * 8_000 + 100 * 200 + 3 * 20_000
    assert money.usd(1_234_567_890) == "$1.23"


def test_ccl_11_the_budget_is_charged_first_and_survives_a_restart(tmp_path):
    path = str(tmp_path / "egress" / "b")
    b = money.Budget(path)
    day, why = b.reserve(70, 100)
    assert day and not why
    day2, why = money.Budget(path).reserve(31, 100)
    assert not day2 and "does not cover" in why
    b.settle(day, 70, 20)
    assert json.load(open(path)) == {"day": day, "spent": 20}
    assert b.reserve(80, 100)[0] == day
    b.settle("2000-01-01", 80, 0)  # a call of another day changes nothing today
    assert json.load(open(path))["spent"] == 100
    json.dump({"day": "2000-01-01", "spent": 100}, open(path, "w"))
    assert b.reserve(100, 100)[0] == day  # a new day
    json.dump({"day": "2999-01-01", "spent": 100}, open(path, "w"))
    assert b.reserve(1, 100)[1]  # the clock was set back: no new budget


@pytest.mark.parametrize(
    "text", ["", "[]", '{"day":"x"}', '{"day":1,"spent":0}', '{"day":"2999-01-01","spent":-5}']
)
def test_ccl_12_a_broken_budget_file_stops_the_cell(tmp_path, text):
    path = tmp_path / "b"
    path.write_text(text)
    b = money.Budget(str(path))
    assert b.reserve(1, 100) == ("", "this cell's budget file cannot be read or written")
    b.settle(time.strftime("%Y-%m-%d"), 1, 0)
    assert path.read_text() == text


def _events(*usages, stop=True):
    out = [{"type": "message_start", "message": {"usage": usages[0]}}]
    out += [{"type": "message_delta", "usage": u} for u in usages[1:]]
    out += [{"type": "message_stop"}] * stop
    return b"".join(b"event: x\ndata: " + json.dumps(e).encode() + b"\n\n" for e in out)


def test_ccl_13_the_meter_reads_a_stream_cut_anywhere():
    start = {
        "input_tokens": 5,
        "cache_creation_input_tokens": 9,
        "cache_read_input_tokens": 7,
        "cache_creation": {"ephemeral_5m_input_tokens": 4},
        "output_tokens": 1,
    }
    raw = _events(start, {"output_tokens": 50})
    for step in (1, 7, len(raw)):
        m = money.Meter(stream=True)
        for i in range(0, len(raw), step):
            m.feed(raw[i : i + step])
        m.end()
        assert m.final
        assert m.use == {"fresh": 5, "write": 9, "write_5m": 4, "read": 7, "out": 50}


def test_ccl_13b_several_deltas_book_the_highest_count():
    m = money.Meter(stream=True)
    m.feed(_events(USAGE, {"output_tokens": 10}, {"output_tokens": 70}))
    assert m.final and m.use["out"] == 70


def test_ccl_14_no_final_usage_is_not_final(monkeypatch):
    monkeypatch.setattr(money, "MAX_LINE", 200)
    for raw in (
        _events(USAGE),  # a stop, but no usage before it
        _events(USAGE, USAGE, stop=False),  # it broke off: more counts may have followed
        _events(USAGE, {"output_tokens": "x"}),
        _events(USAGE, None),
        b"data: {\ndata: []\ndata: " + b"[" * 100 + b'\ndata: {"type":"message_start"}\n',
        b"data: " + b"x" * 300,
    ):
        m = money.Meter(stream=True)
        m.feed(raw)
        assert not m.final
    m.feed(b"the rest of the long line\n" + _events(USAGE, USAGE))
    assert m.final  # reading goes on after a line that was too long
    for raw, final in ((b'{"usage":{"output_tokens":-3}}', True), (b"[]", False), (b"{", False)):
        m = money.Meter(stream=False)
        m.feed(raw)
        assert not m.final
        m.end()
        assert m.final is final and m.use["out"] == 0


# ── the proxy ────────────────────────────────────────────────────────────────


class Vendor:
    """The fake vendor: records each call, answers `parts`; an Event in `parts` is waited for."""

    def __init__(self, status=200, parts=None, headers=None, boom=None, late=None):
        self.calls, self.closed, self.was_cut = [], threading.Event(), threading.Event()
        self.status, self.boom, self.late = status, boom, late
        self.parts = [_events(USAGE, USAGE)] if parts is None else parts
        self.headers = {"content-type": "text/event-stream", **(headers or {})}

    def __call__(self, path, headers, body):
        self.calls.append((path, headers, json.loads(body)))
        if self.boom:
            raise self.boom
        self.todo = list(self.parts)
        return self

    def begin(self):
        if self.late:  # no status line before somebody hangs up
            assert self.closed.wait(10)
            raise self.late

    def header(self, name):
        return self.headers.get(name, "")

    def read(self):
        part = self.todo.pop(0) if self.todo else b""
        if part is None:  # the vendor thinks until somebody hangs up
            assert self.closed.wait(10)
            raise ValueError("Read on closed or unwrapped SSL socket.")
        return part

    def cut(self):
        self.was_cut.set()
        self.closed.set()

    def close(self):
        self.closed.set()


@pytest.fixture
def start(tmp_path):
    made, short = [], tempfile.mkdtemp(prefix="ccl-")  # a unix socket path must be short

    def go(vendor, budget=100, state=None, **kw):
        state = state or (lambda: proxy.State("", budget * money.NANO))
        path = os.path.join(short, f"{len(made)}.sock")
        srv = proxy.Proxy(_cfg(tmp_path), "acme", "f1", KEY, path, vendor, state, **kw)
        threading.Thread(target=srv.serve_forever, args=(0.01,), daemon=True).start()
        made.append(srv)
        return srv

    yield go
    for srv in made:
        srv.shutdown()
        srv.server_close()
    shutil.rmtree(short)


GOOD = {"Host": HOST, "Content-Type": "application/json", "anthropic-version": proxy.VERSION}


def _open(srv):
    s = socket.socket(socket.AF_UNIX)
    s.settimeout(10)
    s.connect(srv.server_address)
    return s


def _send(srv, body=None, path="/v1/messages?beta=true", method="POST", headers=None, extra=()):
    """`(status, headers, body)`; `headers` replaces, None in it drops; `extra` adds raw lines."""
    body = _raw(stream=True) if body is None else body
    head = {**GOOD, "Content-Length": str(len(body)), **(headers or {})}
    lines = [f"{k}: {v}" for k, v in head.items() if v is not None]
    raw = "\r\n".join([f"{method} {path} HTTP/1.1", *lines, *extra, "", ""]).encode()
    s = _open(srv)
    s.sendall(raw + body)
    r = http.client.HTTPResponse(s, method=method)
    r.begin()
    out = r.status, dict(r.getheaders()), r.read()
    s.close()
    return out


def _why(got):
    return json.loads(got[2])["error"]["message"]


def _log(srv, n=1):
    """The audit rows, once there are `n` (a row is written after the answer)."""
    end = time.monotonic() + 10
    while True:
        try:
            rows = [json.loads(x) for x in open(srv.log_path)]
        except FileNotFoundError:
            rows = []
        if len(rows) >= n or time.monotonic() > end:
            return rows
        threading.Event().wait(0.01)


def _spent(srv):
    return json.load(open(srv.budget.path))["spent"]


def test_ccl_20_a_call_goes_out_with_the_hosts_key_and_only_known_headers(start):
    vendor = Vendor(
        headers={"request-id": "r1", "anthropic-organization-id": "ORG", "x-ratelimit": "9"}
    )
    srv = start(vendor)
    beta = "effort-2025-11-24"
    got = _send(
        srv,
        headers={
            "Authorization": "Bearer placeholder",
            "x-api-key": "attacker",
            "anthropic-beta": beta,
            "anthropic-workspace-id": "w",
            "anthropic-user-profile-id": "p",
            "X-Other": "1",
        },
    )
    assert got[0] == 200 and got[2] == vendor.parts[0]
    assert {k.lower() for k in got[1]} == {"server", "date", "content-type", "request-id"}
    path, headers, body = vendor.calls[0]
    assert path == "/v1/messages" and body == _req(stream=True)
    assert headers == {
        "Content-Type": "application/json",
        "Anthropic-Version": proxy.VERSION,
        "X-Api-Key": KEY,
        "Anthropic-Beta": beta,
    }
    row = _log(srv)[0]
    real = 100 * 4_000 + 10 * 20_000
    assert (row["verdict"], row["model"], row["cost"]) == ("ALLOW", MODEL, real)
    assert _spent(srv) == real
    text = open(srv.log_path).read()
    assert KEY not in text and "hi" not in text and "placeholder" not in text
    assert stat.S_IMODE(os.stat(srv.log_path).st_mode) == 0o600


def test_ccl_21_counting_tokens_is_checked_the_same_and_costs_nothing(start):
    vendor = Vendor(parts=[b'{"input_tokens":3}'])
    srv = start(vendor)
    req = {"model": MODEL, "messages": []}
    assert _send(srv, json.dumps(req).encode(), "/v1/messages/count_tokens")[0] == 200
    assert vendor.calls[0][0] == "/v1/messages/count_tokens"
    bad = {**req, **_user({"type": "image", "source": URL})}
    got = _send(srv, json.dumps(bad).encode(), "/v1/messages/count_tokens")
    assert got[0] == 400 and "source.type: url is not allowed" in _why(got)
    assert not os.path.exists(srv.budget.path) and len(vendor.calls) == 1


@pytest.mark.parametrize(
    ("method", "path"),
    [
        ("GET", "/v1/messages"),
        ("PUT", "/v1/messages"),
        ("POST", "/v1/messages/batches"),
        ("POST", "/v1/messages/"),
        ("POST", "/v1/messages?beta=true&x=1"),
        ("POST", "/v1/%6dessages"),
        ("POST", "/v1/files/../messages"),
        ("POST", "//v1/messages"),
        ("POST", "https://api.anthropic.com/v1/messages"),
        ("GET", "/v1/models"),
        ("POST", "/v1/files"),
        ("DELETE", "/v1/files/f"),
        ("PATCH", "/v1/skills"),
        ("OPTIONS", "/v1/messages"),
    ],
)
def test_ccl_22_every_other_call_is_refused_here(start, method, path):
    vendor = Vendor()
    got = _send(start(vendor), b"", path, method)
    assert got[0] == 403 and not vendor.calls
    assert got[1]["X-Should-Retry"] == "false"


@pytest.mark.parametrize(
    ("headers", "extra", "code"),
    [
        ({"Origin": "null"}, (), 403),
        ({"Host": "evil.example"}, (), 403),
        ({"Host": None}, (), 403),
        ({}, (f"Host: {HOST}",), 400),
        ({"Content-Type": "text/plain"}, (), 415),
        ({"Content-Type": None}, (), 415),
        ({"Transfer-Encoding": "chunked"}, (), 411),
        ({"Content-Encoding": "gzip"}, (), 411),
        ({"Content-Length": None}, (), 411),
        ({"Content-Length": "-1"}, (), 411),
        ({"Content-Length": "9" * 13}, (), 411),
        ({"Content-Length": str(proxy.MAX_BODY + 1)}, (), 413),
        ({}, ("Content-Length: 5",), 400),
        ({"anthropic-version": "2099-01-01"}, (), 400),
        ({"anthropic-beta": "mcp-client-2026-11-21"}, (), 400),
    ],
)
def test_ccl_23_headers_of_a_page_or_a_smuggler_are_refused(start, headers, extra, code):
    vendor = Vendor()
    assert _send(start(vendor), headers=headers, extra=extra)[0] == code
    assert not vendor.calls


def test_ccl_24_the_probe_is_answered_here(start):
    srv = start(Vendor())
    assert _send(srv, b"", "/api/hello", "HEAD")[0] == 200
    assert _send(srv, b"", "/v1/messages", "HEAD")[0] == 403


def test_ccl_25_a_short_body_and_a_model_without_a_price(start):
    vendor = Vendor()
    srv = start(vendor)
    s = _open(srv)
    head = "".join(f"{k}: {v}\r\n" for k, v in {**GOOD, "Content-Length": "99"}.items())
    s.sendall(f"POST /v1/messages HTTP/1.1\r\n{head}\r\n{{".encode())
    s.shutdown(socket.SHUT_WR)
    assert b"the body ended early" in s.recv(65536) + s.recv(65536)
    s.close()
    got = _send(srv, _raw(model="claude-mythos-5-2"))
    assert got[0] == 400 and "not one a cell may use" in _why(got) and not vendor.calls


def test_ccl_26_a_setting_that_says_no_stops_every_call(start):
    vendor = Vendor()
    got = _send(start(vendor, state=lambda: proxy.State("claude is off")))
    assert got[0] == 403 and _why(got) == "cct: claude is off" and not vendor.calls


def test_ccl_27_the_budget_stops_the_call_before_it_is_made(start):
    vendor = Vendor()
    srv = start(vendor, budget=1)
    got = _send(srv, _raw(**_user({"type": "document", "source": PDF})))  # the whole window
    assert got[0] == 403 and "budget for today" in _why(got) and not vendor.calls
    assert _send(srv)[0] == 200


def test_ccl_28_calls_a_minute_and_calls_at_once(start, monkeypatch):
    monkeypatch.setattr(proxy, "PER_MINUTE", 2)
    monkeypatch.setattr(proxy, "MAX_CALLS", 1)
    srv = start(Vendor())
    srv.slots.acquire()
    big = _raw(system="x" * (1 << 20))  # read away, not held; the refusal still arrives
    got = _send(srv, big)
    assert got[0] == 429 and "same time" in _why(got) and got[1]["Retry-After"] == "2"
    srv.slots.release()
    assert [_send(srv)[0], _send(srv)[0]] == [200, 200]  # the refused one did not count
    got = _send(srv)
    assert got[0] == 429 and "in a minute" in _why(got)
    srv._recent[0] -= 61
    assert _send(srv)[0] == 200


@pytest.mark.parametrize(
    ("status", "headers", "code", "says", "kept"),
    [
        (401, {}, 502, "key was refused", False),
        (403, {}, 502, "key was refused", False),
        (429, {"retry-after": "30"}, 429, "rate limit", False),
        (404, {}, 404, "refused the request", False),
        (413, {}, 413, "refused the request", False),
        (302, {"location": "https://x.example"}, 502, "had an error", True),
        (408, {}, 502, "had an error", True),
        (529, {"retry-after": "soon"}, 529, "had an error", False),
        (500, {}, 500, "had an error", True),  # it may have been billed
    ],
)
def test_ccl_29_a_vendor_error_never_shows_the_account(start, status, headers, code, says, kept):
    vendor = Vendor(status, [b"organization ORG-1 " + KEY.encode()], headers)
    srv = start(vendor)
    got = _send(srv)
    assert got[0] == code and says in _why(got)
    assert b"ORG-1" not in got[2] and KEY.encode() not in got[2] and len(vendor.calls) == 1
    assert got[1].get("Retry-After") == {429: "30", 529: "5", 302: "5", 408: "5", 500: "5"}.get(
        status
    )
    assert _log(srv)[0]["status"] == code
    assert bool(_spent(srv)) is kept


def test_ccl_29b_one_body_is_parsed_at_a_time(start, monkeypatch):
    srv, real, locked = start(Vendor()), vet.vet, []

    def spy(raw, **kw):
        locked.append(srv.parsing.locked())
        return real(raw, **kw)

    monkeypatch.setattr(vet, "vet", spy)
    assert _send(srv)[0] == 200 and locked == [True] and not srv.parsing.locked()


@pytest.mark.parametrize(
    ("body", "says"),
    [
        (b'{"error":{"message":"max_tokens: too\\u001b large"}}', "max_tokens: too\\x1b large"),
        (b'{"error":{"message":"bad key ' + KEY.encode() + b'"}}', "the vendor refused"),
        (b'{"error":{"message":"bad key \\u0046' + KEY[1:].encode() + b'"}}', "vendor refused"),
        (b'{"error":{"message":5}}', "the vendor refused"),
        (b"<html>", "the vendor refused"),
        (b"x" * (proxy.MAX_ERROR + 9), "the vendor refused"),
    ],
)
def test_ccl_30_a_400_keeps_its_text_but_never_the_key(start, body, says):
    got = _send(start(Vendor(400, [body])))
    assert got[0] == 400 and says in _why(got) and KEY.encode() not in got[2]


@pytest.mark.parametrize("boom", [OSError(KEY), http.client.BadStatusLine(KEY), ValueError(KEY)])
def test_ccl_31_no_answer_keeps_the_reservation_and_hides_the_reason(start, boom):
    srv = start(Vendor(boom=boom))
    got = _send(srv)
    assert got[0] == 502 and KEY.encode() not in got[2]
    assert KEY not in json.dumps(_log(srv)) and _spent(srv) > 0


def test_ccl_32_an_answer_that_breaks_off_costs_its_reservation(start):
    vendor = Vendor(parts=[_events(USAGE), None])
    srv = start(vendor)
    vendor.closed.set()  # the vendor's side is cut at once
    assert _send(srv)[2] == vendor.parts[0]
    row = _log(srv)[0]
    assert row["why"] == "the answer broke off" and "tokens" not in row
    assert _spent(srv) == row["cost"] > 100 * 4_000


@pytest.mark.parametrize("late", [None, OSError(KEY)])  # OSError: it hangs before the status
@pytest.mark.parametrize("who", ["cell", "setting"])
def test_ccl_33_a_gone_cell_or_a_changed_setting_hangs_up_at_the_vendor(start, who, late):
    vendor, off = Vendor(parts=[_events(USAGE), None], late=late), []
    state = lambda: proxy.State("net is none") if off else proxy.State("", money.NANO)  # noqa: E731
    srv = start(vendor, state=state, watch_s=0.02)
    s = _open(srv)
    body = _raw(stream=True)
    head = "".join(f"{k}: {v}\r\n" for k, v in {**GOOD, "Content-Length": len(body)}.items())
    s.sendall(f"POST /v1/messages HTTP/1.1\r\n{head}\r\n".encode() + body)
    assert late or s.recv(10)
    assert not vendor.closed.wait(0.1)  # the watcher looked, and all was well
    if who == "cell":
        s.close()
    else:
        off.append(1)
    assert vendor.was_cut.wait(5)  # by the watcher, not by the end of the call
    row = _log(srv)[0]
    assert row["why"] == {"cell": "the cell hung up", "setting": "net is none"}[who]
    assert _spent(srv) == row["cost"]
    s.close()


def test_ccl_34_a_cell_that_does_not_read_ends_in_the_log(start, monkeypatch):
    srv = start(Vendor(parts=[_events(USAGE)] * 2))

    def broken(self, answer, meter):
        raise BrokenPipeError

    monkeypatch.setattr(proxy._Handler, "_stream", broken)
    s = _open(srv)
    body = _raw()
    head = "".join(f"{k}: {v}\r\n" for k, v in {**GOOD, "Content-Length": len(body)}.items())
    s.sendall(f"POST /v1/messages HTTP/1.1\r\n{head}\r\n".encode() + body)
    assert s.recv(10) == b""
    s.close()
    assert _log(srv)[0]["why"] == "the connection broke off"


def test_ccl_35_a_socket_that_cannot_be_asked_counts_as_gone():
    a, b = socket.socketpair()
    h = object.__new__(proxy._Handler)
    h.connection = a
    assert not h._gone()
    b.send(b"x")
    assert not h._gone()  # it said something more, it is still there
    a.close()
    b.close()
    assert h._gone()


def test_ccl_36_refusals_do_not_fill_the_log(start, monkeypatch):
    monkeypatch.setattr(egressbroker, "REFUSE_ROWS", 2)
    srv = start(Vendor())
    for _ in range(5):
        srv.audit({"verdict": "DENY"})
    assert len(_log(srv)) == 2
    srv._denies.start -= 61
    srv.audit({"verdict": "ALLOW"})
    assert [r.get("not_listed") for r in _log(srv, 4)[2:]] == [3, None]


def test_ccl_37_the_real_call_checks_tls_and_wakes_a_reader(monkeypatch):
    seen = {}

    class Sock:
        def shutdown(self, how):
            seen["shutdown"] = how
            raise OSError

    class Resp:
        status = 200

        def getheader(self, name):
            return {"a": "1"}.get(name)

        def read1(self, n):
            return b"x" * min(n, 3)

    class Conn:
        def __init__(self, host, port, timeout, context):
            seen.update(host=host, port=port, timeout=timeout, context=context, closed=0)
            self.sock = Sock()

        def request(self, *a, **kw):
            if seen.get("fail"):
                raise OSError("down")
            seen["request"] = (a, kw)

        def getresponse(self):
            return Resp()

        def close(self):
            seen["closed"] += 1

    monkeypatch.setattr(proxy.http.client, "HTTPSConnection", Conn)
    monkeypatch.setenv("HTTPS_PROXY", "http://127.0.0.1:9")
    got = proxy.call_vendor("/v1/messages", {"H": "1"}, b"{}")
    assert got.status == 0
    got.begin()
    assert (seen["host"], seen["port"]) == ("api.anthropic.com", 443)
    assert seen["context"].check_hostname and seen["context"].verify_mode.name == "CERT_REQUIRED"
    assert seen["request"] == (("POST", "/v1/messages"), {"body": b"{}", "headers": {"H": "1"}})
    assert (got.status, got.header("a"), got.header("b"), got.read()) == (200, "1", "", b"xxx")
    got.close()
    assert seen["shutdown"] == socket.SHUT_RDWR and seen["closed"] == 1
    seen["fail"] = True
    with pytest.raises(OSError, match="down"):
        proxy.call_vendor("/v1/messages", {}, b"")
    assert seen["closed"] == 1


def test_ccl_38_a_bug_in_a_handler_prints_its_kind_only(start, monkeypatch, capfd):
    srv = start(Vendor())
    for boom in (OSError(KEY), RuntimeError(KEY)):

        def state(b=boom):
            raise b

        monkeypatch.setattr(srv, "state", state)
        s = _open(srv)
        body = _raw()
        head = "".join(f"{k}: {v}\r\n" for k, v in {**GOOD, "Content-Length": len(body)}.items())
        s.sendall(f"POST /v1/messages HTTP/1.1\r\n{head}\r\n".encode() + body)
        assert s.recv(10) == b""
        s.close()
        try:
            raise boom
        except (OSError, RuntimeError):
            srv.handle_error(None, None)
    err = capfd.readouterr().err
    assert "a request failed (RuntimeError)" in err and "OSError" not in err and KEY not in err


# ── the setting, the socket, the verbs ───────────────────────────────────────


@pytest.fixture
def cell(tmp_path, monkeypatch):
    """A provisioned cell acme/f1 under a short temp root; yields its Config."""
    short = tempfile.mkdtemp(prefix="ccl-")
    monkeypatch.setattr(isolation, "CELLS_ROOT", os.path.join(short, "cells"))
    monkeypatch.setattr(unit, "RUN", os.path.join(short, "run"))
    monkeypatch.setattr(unit, "_ROOT_SOCKETS", ())  # not this host's own
    os.makedirs(os.path.join(short, "cells", "acme--f1", "sock"))
    os.mkdir(os.path.join(short, "run"), 0o700)
    cfg = _cfg(tmp_path, CCT_DIR=os.path.join(short, "cct"), CCT_PLUGINS="cellclaude")
    orgs.add_org_file(cfg, "acme")
    yield cfg
    shutil.rmtree(short)


def test_ccl_40_a_cell_may_call_only_when_its_setting_says_so(cell, monkeypatch):
    eff = {"state": "on", "cell": "acme/f1"}
    mode = {"mode": "allowlist"}
    monkeypatch.setattr(isolation, "effective_sandbox", lambda *_: eff)
    monkeypatch.setattr(egressbroker, "effective", lambda *_: mode)

    def why():
        return proxy.cell_state(cell, "acme", "f1").why

    assert why() == "claude is off for this cell"  # slice 1: nothing sets it
    eff.update(claude="proxy")
    assert "no claude budget" in why()
    for bad in (True, "5", -1):
        eff.update(claude_budget=bad)
        assert "no claude budget" in why()
    eff.update(claude_budget=5)
    assert proxy.cell_state(cell, "acme", "f1") == ("", 5 * money.NANO)
    mode["mode"] = "none"
    assert "nothing leaves it" in why()
    del mode["mode"]
    assert "cannot be read" in why()
    eff.update(cell="acme")
    assert "no cell of its own" in why()
    eff.update(cell="acme/f1", state="off")
    assert "no cell of its own" in why()


def test_ccl_41_slice_1_lets_no_real_setting_through(cell):
    assert proxy.cell_state(cell, "acme", "f1").why


def test_ccl_42_serve_needs_the_cell_the_hardening_and_the_key(cell, monkeypatch, tmp_path):
    with pytest.raises(CctError, match="no provisioned cell"):
        proxy.serve(cell, "acme", "other")
    with pytest.raises(CctError, match="none of the hidden paths exists"):
        proxy.serve(cell, "acme", "f1")
    os.makedirs(cell.token_dir)
    with pytest.raises(CctError, match="is readable from here"):
        proxy.serve(cell, "acme", "f1")
    os.chmod(cell.token_dir, 0)  # what the unit's hardening makes of it
    monkeypatch.delenv("CREDENTIALS_DIRECTORY", raising=False)
    with pytest.raises(CctError, match="no key from systemd"):
        proxy.serve(cell, "acme", "f1")
    creds = tmp_path / "creds"
    creds.mkdir()
    monkeypatch.setenv("CREDENTIALS_DIRECTORY", str(creds))
    with pytest.raises(CctError, match="no key from systemd"):
        proxy.serve(cell, "acme", "f1")
    (creds / "key").write_text(KEY + "\n")
    served = []
    monkeypatch.setattr(proxy.Proxy, "serve_forever", lambda srv: served.append(srv.key))
    watched = threading.Event()
    monkeypatch.setattr(egressbroker, "watch", lambda *_: watched.set())
    assert proxy.serve(cell, "acme", "f1") == 0
    assert served == [KEY] and watched.wait(10)
    os.chmod(cell.token_dir, 0o700)  # so that the fixture can clean up


def _verb(cfg, *argv):
    return cli.cmd_sandbox_model(cfg, list(argv))


@pytest.fixture
def loaded(cell, monkeypatch):
    for name, fresh in (("SERVICES", {}), ("SUBCOMMANDS", {}), ("_loaded", set())):
        monkeypatch.setattr(plugins, name, fresh)
    monkeypatch.setattr(orgs, "resolve_org", lambda _cfg, raw: raw if raw == "acme" else None)
    cellclaude.register(plugins.PluginApi("cellclaude", cellclaude.PLUGIN))
    return cell


def test_ccl_43_the_key_goes_into_a_private_file_in_memory(loaded, monkeypatch, capfd):
    cfg = loaded
    path = os.path.join(unit.RUN, "cct-cellclaude", "acme--f1", "key")
    for bad in ("", "short", "has a space in it 0123", KEY + "\nX-Evil: 1"):
        monkeypatch.setattr(unit.secretprov, "read_or_empty", lambda *_, b=bad: b)
        with pytest.raises(CctError, match="no usable secret cellclaude_key_acme--f1"):
            _verb(cfg, "claude-key", "acme", "f1")
    asked = []

    def read(name, _env):
        asked.append(name)
        return KEY

    monkeypatch.setattr(unit.secretprov, "read_or_empty", read)
    assert _verb(cfg, "claude-key", "acme", "f1") == 0
    open(path + ".new", "w").close()  # a run that was killed left this
    assert _verb(cfg, "claude-key", "acme", "f1") == 0
    assert open(path).read() == KEY and asked == ["cellclaude_key_acme--f1"] * 2
    assert stat.S_IMODE(os.stat(path).st_mode) == 0o600
    assert os.listdir(os.path.dirname(path)) == ["key"]
    os.chmod(os.path.dirname(path), 0o755)
    with pytest.raises(CctError, match="cannot write a private file") as e:
        _verb(cfg, "claude-key", "acme", "f1")
    assert KEY not in str(e.value) + "".join(capfd.readouterr())
    os.chmod(os.path.dirname(path), 0o700)
    os.unlink(path)
    os.mkdir(path)  # the last step fails: no copy may stay behind
    with pytest.raises(CctError, match="cannot write a private file"):
        _verb(cfg, "claude-key", "acme", "f1")
    assert os.listdir(os.path.dirname(path)) == ["key"]


def test_ccl_44_the_units_hide_the_logins_and_drop_the_file(loaded, capsys, monkeypatch):
    cfg = loaded
    os.makedirs(os.path.join(cfg.home, ".claude-b"))
    cfg.env[unit.HIDE_KEY] = "/srv/secret-store:"
    cfg.env["TMUX_TMPDIR"] = "/srv/tmux"
    monkeypatch.setattr(unit, "_ROOT_SOCKETS", ("/run/docker.sock",))
    assert _verb(cfg, "claude-unit", "acme", "f1") == 0
    out = capsys.readouterr().out
    key, prox = out.split("# cct-claude-acme--f1.service\n")
    limit = "StartLimitIntervalSec=60\nStartLimitBurst=5\n\n[Service]"
    assert limit in key and limit in prox
    assert "Type=oneshot" in key and '"claude-key" "acme" "f1"' in key
    for line in (
        "Type=exec",
        "Requires=cct-claude-key-acme--f1.service",
        "After=cct-claude-key-acme--f1.service",
        "LoadCredential=key:%t/cct-cellclaude/acme--f1/key",
        f'InaccessiblePaths="-{cfg.home}/.claude-b"',
        f'InaccessiblePaths="-{cfg.token_dir}"',
        'InaccessiblePaths="-/srv/secret-store"',
        f'InaccessiblePaths="-{unit.RUN}/bus"',
        f'InaccessiblePaths="-{unit.RUN}/cc-socks"',
        'InaccessiblePaths="-/run/docker.sock"',
        f'InaccessiblePaths="-/srv/tmux/tmux-{os.getuid()}"',
        "ProtectSystem=strict",
    ):
        assert line in prox.splitlines(), line
    drop = "/usr/bin/rm -f %t/cct-cellclaude/acme--f1/key %t/cct-cellclaude/acme--f1/key.new"
    assert f"ExecStartPost={drop}\nExecStopPost={drop}\n" in prox
    cfg.env[unit.HIDE_KEY] = "/a b"
    with pytest.raises(CctError, match="not a plain absolute path"):
        _verb(cfg, "claude-unit", "acme", "f1")


def test_ccl_45_only_a_plain_cell_name_reaches_a_unit_or_a_path(loaded, monkeypatch):
    for slug in ("a%n--f", "a b", "../x", 'a"b', "a\nb", "-a", "", "A--f"):
        monkeypatch.setattr(isolation, "cell_name", lambda *_, s=slug: s)
        with pytest.raises(CctError, match="not a plain fleet cell name"):
            unit.slug_of(loaded, "acme", "f1")
    monkeypatch.setattr(isolation, "cell_name", lambda *_: "acme")
    with pytest.raises(CctError, match="not a plain fleet cell name"):
        unit.slug_of(loaded, "acme", "")


def test_ccl_46_the_verbs_need_a_known_org_and_two_words(loaded):
    with pytest.raises(CctError, match="no such org"):
        _verb(loaded, "claude-unit", "nope", "f1")
    with pytest.raises(CctError, match="usage"):
        _verb(loaded, "claude-unit", "acme")


def test_ccl_47_without_the_plugin_the_unit_does_not_loop(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(plugins, "SUBCOMMANDS", {})
    assert _verb(_cfg(tmp_path), "claude-proxy", "acme", "f1") == 0
    assert "Add cellclaude to CCT_PLUGINS" in capsys.readouterr().err
    with pytest.raises(CctError, match="needs plugin 'cellclaude'"):
        _verb(_cfg(tmp_path), "claude-unit", "acme", "f1")
