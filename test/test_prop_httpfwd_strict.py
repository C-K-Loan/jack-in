"""Bug-class properties: the plain-http forward sends a head every origin reads one way (#1324).

Before #1324 a bare CR in a header value went through to the origin: the broker saw one header,
a lenient origin saw two, and the second could be a `Transfer-Encoding` or a whole second request
(request smuggling past the broker's per-request rules and limits). The class is "a forwarder and
an origin disagree about where a header or a request ends", so the head is generated: any header
names and values, with control characters, repeated and conflicting framing headers, folded and
colon-less lines, both line ends, over-long lines, and a generated absolute-form target.

The real `httpfwd.rewrite` runs on what the broker's handler would have read off the socket:

  S1  a head it forwards holds no CR, LF, NUL or other control character outside its own CRLF
      line ends, one `Host` (the target's authority), one `Connection` (`close`, or `Upgrade`
      exactly when the request asked to upgrade), no `Proxy-*` or `Keep-Alive`, and one way to
      find the body's end: never Content-Length with Transfer-Encoding, a Transfer-Encoding only
      as the single word `chunked`, Content-Length values all the same digits
  S2  the verdict is exactly the stated rule: refused (400, or 431 for an over-long line) when
      a line is not `token: value` free of control characters, or the framing headers above are
      broken, or a second Host is sent; otherwise forwarded with every other header unchanged
      and in order
  S3  where the broker dials comes from the request target alone, whatever the headers say, and
      a refusal names `host:port`, never a path; a target that is not plain `http://host[:port]`
      is refused before any header is read
"""

import re
from typing import NamedTuple

from hypothesis import example, given, settings
from hypothesis import strategies as st

from cct import httpfwd

BUGPROP = settings(derandomize=True, database=None, deadline=None, max_examples=400)

CTL = re.compile(rb"[\x00-\x08\x0a-\x1f\x7f]")  # every control character but HTAB
TOKEN = re.compile(rb"[!#$%&'*+.^_`|~0-9A-Za-z-]+")
DIGITS = re.compile(rb"[0-9]+")
NOT_FORWARDED = (b"host", b"connection", b"keep-alive")

NAME = st.sampled_from(
    [
        b"Transfer-Encoding",
        b"Content-Length",
        b"Host",
        b"X-A",
        b"Upgrade",
        b"Proxy-Authorization",
        b"proxy-connection",
        b"Connection",
        b"Keep-Alive",
        b"transfer-encoding",
        b"content-length",
        b"host",
        b"Accept",
        b"X A",
        b"X-A ",
        b" X-Folded",
        b"\tfolded",
        b"X-\xe9",
        b"",
    ]
)
WORD = st.sampled_from(
    [
        b"chunked",
        b"5",
        b" chunked\t",
        b"Chunked",
        b"gzip, chunked",
        b"chunked, chunked",
        b" 5 ",
        b"05",
        b"5, 5",
        b"+5",
        b"\xb2",
        b"",
        b"origin.example",
        b"evil.example",
        b"websocket",
        b"close",
        b"a\rTransfer-Encoding: chunked",
        b"a\r\rGET http://evil.example/ HTTP/1.1",
    ]
)
PIECE = st.sampled_from(
    [b"a", b" ", b"\t", b"\r", b"\x00", b"\x0b", b"\x1f", b"\x7f", b"\xe9", b":"]
)
VALUE = st.one_of(WORD, st.lists(PIECE, max_size=5).map(b"".join))
EOL = st.sampled_from([b"\r\n", b"\n"])
FIELD = st.builds(lambda name, value, eol: name + b":" + value + eol, NAME, VALUE, EOL)
ODD_LINE = st.sampled_from(
    [
        b"no colon here\r\n",
        b"X-Long: " + b"a" * 2040,  # what a read capped at 2048 bytes returns: no line end
        b" obs-fold of the line before\r\n",
    ]
)
HEADS = st.lists(st.one_of(FIELD, FIELD, FIELD, ODD_LINE), max_size=6)

HOST = st.sampled_from(["origin.example", "192.0.2.7", "a.b.example"])
PORT = st.sampled_from([None, 80, 8080, 65535, 1])
PATHS = {"/": "/", "": "/", "/a/b?c=d": "/a/b?c=d", "?q=1": "/?q=1", "#frag": "/", "/x#y": "/x#y"}
SCHEME = st.sampled_from(["http://", "HTTP://"])
METHOD = st.sampled_from(["GET", "POST", "PUT", "DELETE", "OPTIONS"])
VERSION = st.sampled_from(["HTTP/1.1", "HTTP/1.0"])
BAD_TARGET = st.sampled_from(
    [
        "https://origin.example/",
        "/just/a/path",
        "http://user@origin.example/",
        "http://user:pw@origin.example/x",
        "http://origin.example:0/",
        "http://origin.example:65536/",
        "http:///no-host",
        "http://:80/",
        "ftp://origin.example/",
        "origin.example:80",
    ]
)


class Request(NamedTuple):
    """A proxy request as the broker's handler holds it after reading the head."""

    method: str
    scheme: str
    host: str
    port: int | None
    path: str
    version: str
    heads: list

    @property
    def authority(self):
        return self.host + f":{self.port}" * (self.port is not None)

    @property
    def parts(self):
        return [self.method, self.scheme + self.authority + self.path, self.version]

    @property
    def dial(self):
        return self.host, self.port or 80


REQUEST = st.builds(
    Request, METHOD, SCHEME, HOST, PORT, st.sampled_from(sorted(PATHS)), VERSION, HEADS
)


def _get(*heads, port=None):
    return Request("GET", "http://", "origin.example", port, "/", "HTTP/1.1", list(heads))


def _rewrite(parts, heads):
    """-> (the forward, None) or (None, the refusal)."""
    raw = " ".join(parts).encode() + b"\r\n"
    try:
        return httpfwd.rewrite(raw, parts, heads), None
    except httpfwd.FwdError as refusal:
        return None, refusal


def _fields(heads):
    """Per header line (lower-case name, trimmed value, the line), or None where no strict reader
    takes the line: no line end, a control character, no colon, a name that is not a token."""
    fields = []
    for item in heads:
        line = item[:-2] if item.endswith(b"\r\n") else item[:-1]
        name, colon, value = line.partition(b":")
        good = item.endswith(b"\n") and not CTL.search(line) and colon and TOKEN.fullmatch(name)
        fields.append((name.lower(), value.strip(b" \t"), line) if good else None)
    return fields


def _values(fields, wanted):
    return [value for name, value, _line in fields if name == wanted]


def _breaks_the_rule(fields):
    """The stated rule over well-formed lines: one Host, one way to find the end of the body."""
    length, coding = _values(fields, b"content-length"), _values(fields, b"transfer-encoding")
    return bool(
        len(_values(fields, b"host")) > 1
        or (length and coding)
        or (coding and [c.lower() for c in coding] != [b"chunked"])
        or any(not DIGITS.fullmatch(value) for value in length)
        or len(set(length)) > 1
    )


SMUGGLE = _get(b"X-A: a\rTransfer-Encoding: chunked\r\n", b"Content-Length: 5\r\n")


@BUGPROP
@given(REQUEST)
@example(SMUGGLE).via("#1324: a bare CR hides a second header from the broker")
@example(_get(b"Upgrade: websocket\r\n", b"Connection: keep-alive, Upgrade\r\n"))
@example(_get(b"Host: evil.example\n", b"Proxy-Authorization: Basic eDp5\r\n", port=8080))
@example(_get(b"Content-Length: 5\r\n", b"content-length: 5\n", b"Keep-Alive: timeout=5\r\n"))
@example(_get(b"Transfer-Encoding: chunked\r\n", b"X-\xe9: 1\r\n"))
@example(_get(b"Content-Length: 5\r\n", b"Transfer-Encoding: chunked\r\n")).via("two body ends")
def test_s1_a_forwarded_head_reads_the_same_way_for_every_origin(request_):
    forward, _refusal = _rewrite(request_.parts, request_.heads)

    if forward is not None:
        assert forward.head.endswith(b"\r\n\r\n")
        lines = forward.head[:-4].split(b"\r\n")
        assert [line for line in lines if CTL.search(line)] == []  # no second way to cut it
        first = f"{request_.method} {PATHS[request_.path]} {request_.version}".encode()
        assert lines[0] == first
        sent = [
            (n.lower(), v.strip(b" \t"), n + c + v)
            for n, c, v in (ln.partition(b":") for ln in lines[1:])
        ]
        assert _values(sent, b"host") == [request_.authority.encode()]
        asked_to_upgrade = bool(_values(sent, b"upgrade"))
        assert _values(sent, b"connection") == [b"Upgrade" if asked_to_upgrade else b"close"]
        assert forward.upgrade is asked_to_upgrade
        assert [n for n, _v, _line in sent if n.startswith(b"proxy-") or n == b"keep-alive"] == []
        assert not _breaks_the_rule(sent)


@BUGPROP
@given(REQUEST)
@example(SMUGGLE).via("#1324")
@example(_get(b"Host: a.example\r\n", b"host: b.example\r\n")).via("#1324: a second Host")
@example(_get(b"Content-Length: 5\r\n", b"Transfer-Encoding: chunked\r\n"))
@example(_get(b"Transfer-Encoding: gzip, chunked\r\n"))
@example(_get(b"Transfer-Encoding: chunked\r\n", b"Transfer-Encoding: chunked\r\n"))
@example(_get(b"Content-Length: 5\r\n", b"Content-Length: 6\r\n"))
@example(_get(b"Content-Length: \xb2\r\n")).via("a digit that is not an ASCII digit")
@example(_get(b"Content-Length: \r\n"))
@example(_get(b"X-A: 1\r\n", b" folded\r\n"))
@example(_get(b"X-A : 1\r\n"))
@example(_get(b"X-A: nul\x00\r\n"))
@example(_get(b"X-A: 1\r\n", b"X-Long: " + b"a" * 2040))
@example(_get(b"X-A: tab\tis fine \xe9\r\n", b"Proxy-Connection: keep-alive\n", b"Accept: */*\n"))
def test_s2_the_verdict_is_exactly_the_stated_rule(request_):
    fields = _fields(request_.heads)
    unreadable = [item for item, field in zip(request_.heads, fields, strict=True) if field is None]
    refused = bool(unreadable) or _breaks_the_rule(fields)

    forward, refusal = _rewrite(request_.parts, request_.heads)

    assert (refusal is not None) == refused
    if refusal is not None:
        too_long = bool(unreadable) and not unreadable[0].endswith(b"\n")
        assert refusal.code == (431 if too_long else 400)
    else:
        kept = [
            line
            for name, _value, line in fields
            if not name.startswith(b"proxy-") and name not in NOT_FORWARDED
        ]
        assert forward.head.split(b"\r\n")[2:-3] == kept  # unchanged, in order


@BUGPROP
@given(REQUEST)
@example(_get(b"Host: evil.example:9\r\n", port=8080)).via("the Host header names another site")
@example(_get(b"Host: evil.example\r\n", b"X-A: \r\r\n"))
def test_s3_the_dial_comes_from_the_target_whatever_the_headers_say(request_):
    host, port = request_.dial

    forward, refusal = _rewrite(request_.parts, request_.heads)

    named = f"{forward.host}:{forward.port}" if forward else refusal.target
    assert named == f"{host}:{port}"


@BUGPROP
@given(METHOD, BAD_TARGET, VERSION, HEADS)
@example("GET", "http://user:pw@origin.example/x", "HTTP/1.1", [b"Host: origin.example\r\n"])
def test_s3_a_target_that_is_not_plain_http_is_refused_before_any_header(
    method, target, version, heads
):
    forward, refusal = _rewrite([method, target, version], heads)

    assert forward is None
    assert (refusal.code, refusal.target) == (400, "")
