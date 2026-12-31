"""What a Messages request of a cell may say. Pure: bytes in, a checked request out, or `Refused`.

The Messages API can fetch URLs, call MCP servers and run tools on the vendor's side, past the
cell's egress broker. So a request is checked by an ALLOW list per level (request, message, block,
source, tool), never by looking for bad words: a tool's own `input` may hold anything. A field
nobody listed is REFUSED by name, never stripped, because half a feature breaks the request in a
way nobody can read. The lists follow the Claude Code version PINNED in etc/org-agent/Containerfile:
a version bump updates them in the same PR.
"""

from __future__ import annotations

import json
import re
from typing import TYPE_CHECKING, Any, NamedTuple, NoReturn

if TYPE_CHECKING:
    from collections.abc import Callable

    Check = Callable[[Any, str, "Seen"], None]

__all__ = ["BETAS", "Refused", "Request", "betas", "parse", "vet"]

MAX_DEPTH = 64
MAX_TOKENS = 64_000  # the largest answer one call may ask for
IMAGE_TOKENS = 5_000  # more than one image costs at the vendor's highest resolution
# What Claude Code sends when CLAUDE_CODE_DISABLE_EXPERIMENTAL_BETAS=1. None adds a body field that
# is not listed below, a server tool or another price.
BETAS = frozenset(
    {
        "claude-code-20250219",
        "interleaved-thinking-2025-05-14",
        "fine-grained-tool-streaming-2025-05-14",
        "context-1m-2025-08-07",
        "effort-2025-11-24",
    }
)
_IMAGES = ("image/jpeg", "image/png", "image/gif", "image/webp")
_BASE64 = re.compile(r"[A-Za-z0-9+/]*={0,2}")
_WORD = re.compile(r"[A-Za-z0-9_.:-]{1,64}")


class Refused(Exception):  # noqa: N818 -- a verdict, not a crash
    """The request may not pass; the text names the field and holds no value of it."""


class Seen:
    """What the request carries that costs money and is not text."""

    def __init__(self) -> None:
        """Nothing seen yet."""
        self.images, self.media_bytes, self.pdf = 0, 0, False


class Request(NamedTuple):
    """A checked request: what to send, and what its cost is estimated from."""

    body: bytes
    model: str
    max_tokens: int
    stream: bool
    input_tokens: int  # a high estimate
    pdf: bool  # its pages cannot be counted here: estimate the whole context window


def _no(path: str, why: str) -> NoReturn:
    raise Refused(f"{path or 'the request'}: {why}")


def _name(key: str) -> str:
    """A field name as it may be shown: the cell chose it, so anything odd is not repeated."""
    return key if _WORD.fullmatch(key) else "(unprintable name)"


def _at(path: str, key: str) -> str:
    return f"{path}.{_name(key)}" if path else _name(key)


# ── small checks ─────────────────────────────────────────────────────────────


def _text(v: Any, path: str, _s: Seen) -> None:
    if not isinstance(v, str):
        _no(path, "must be text")


def _flag(v: Any, path: str, _s: Seen) -> None:
    if not isinstance(v, bool):
        _no(path, "must be true or false")


def _number(v: Any, path: str, _s: Seen) -> None:
    if isinstance(v, bool) or not isinstance(v, (int, float)):
        _no(path, "must be a number")


def _free(v: Any, path: str, _s: Seen) -> None:
    """The cell's own data (a tool's input or schema): the vendor's servers never act on it."""
    if not isinstance(v, dict):
        _no(path, "must be an object")


def _one_of(*allowed: str) -> Check:
    def check(v: Any, path: str, _s: Seen) -> None:
        if not isinstance(v, str) or v not in allowed:
            _no(path, f"must be one of {', '.join(allowed)}")

    return check


def _or_null(inner: Check) -> Check:
    def check(v: Any, path: str, s: Seen) -> None:
        if v is not None:
            inner(v, path, s)

    return check


def _each(inner: Check) -> Check:
    def check(v: Any, path: str, s: Seen) -> None:
        if not isinstance(v, list):
            _no(path, "must be a list")
        for i, item in enumerate(v):
            inner(item, f"{path}[{i}]", s)

    return check


def _fields(**known: Check) -> Check:
    """An object with these fields only."""

    def check(v: Any, path: str, s: Seen) -> None:
        if not isinstance(v, dict):
            _no(path, "must be an object")
        for k, item in v.items():
            if k not in known:
                _no(_at(path, k), "is not allowed in a cell")
            known[k](item, _at(path, k), s)

    return check


def _by_type(kinds: dict[str, Check], default: str = "") -> Check:
    """An object whose `type` picks the check (`default` when it has none)."""

    def check(v: Any, path: str, s: Seen) -> None:
        if not isinstance(v, dict):
            _no(path, "must be an object")
        kind = v.get("type")
        kind = default if kind is None else kind
        if not isinstance(kind, str) or kind not in kinds:
            shown = _name(kind) if isinstance(kind, str) else "?"
            _no(_at(path, "type"), f"{shown or '(none)'} is not allowed in a cell")
        kinds[kind](v, path, s)

    return check


def _text_or(inner: Check) -> Check:
    def check(v: Any, path: str, s: Seen) -> None:
        if not isinstance(v, str):
            inner(v, path, s)

    return check


# ── the request, from the inside out ─────────────────────────────────────────

_CACHE = _or_null(_fields(type=_one_of("ephemeral"), ttl=_one_of("5m", "1h")))
_DIRECT = _fields(type=_one_of("direct"))


def _data(v: Any, path: str, s: Seen) -> None:
    _text(v, path, s)
    if not _BASE64.fullmatch(v):
        _no(path, "must be base64")
    s.media_bytes += len(v)


def _image_data(v: Any, path: str, s: Seen) -> None:
    _data(v, path, s)
    s.images += 1


def _pdf_data(v: Any, path: str, s: Seen) -> None:
    _data(v, path, s)
    s.pdf = True


_CITATION = _by_type(
    {
        kind: _fields(
            type=_text,
            cited_text=_text,
            document_index=_number,
            document_title=_or_null(_text),
            **{f"start_{unit}_index" if unit != "page" else "start_page_number": _number},
            **{f"end_{unit}_index" if unit != "page" else "end_page_number": _number},
        )
        for kind, unit in (
            ("char_location", "char"),
            ("page_location", "page"),
            ("content_block_location", "block"),
        )
    }
)
_TEXT_BLOCK = _fields(
    type=_text, text=_text, cache_control=_CACHE, citations=_or_null(_each(_CITATION))
)
_IMAGE_BLOCK = _fields(
    type=_text,
    source=_by_type(
        {"base64": _fields(type=_text, media_type=_one_of(*_IMAGES), data=_image_data)}
    ),
    cache_control=_CACHE,
)
_DOCUMENT_BLOCK = _fields(
    type=_text,
    source=_by_type(
        {
            "base64": _fields(type=_text, media_type=_one_of("application/pdf"), data=_pdf_data),
            "text": _fields(type=_text, media_type=_one_of("text/plain"), data=_text),
            "content": _fields(
                type=_text,
                content=_text_or(_each(_by_type({"text": _TEXT_BLOCK, "image": _IMAGE_BLOCK}))),
            ),
        }
    ),
    title=_or_null(_text),
    context=_or_null(_text),
    citations=_or_null(_fields(enabled=_flag)),
    cache_control=_CACHE,
)
_SHOWN: dict[str, Check] = {
    "text": _TEXT_BLOCK,
    "image": _IMAGE_BLOCK,
    "document": _DOCUMENT_BLOCK,
}
_BLOCK = _by_type(
    {
        **_SHOWN,
        "tool_use": _fields(
            type=_text, id=_text, name=_text, input=_free, cache_control=_CACHE, caller=_DIRECT
        ),
        "tool_result": _fields(
            type=_text,
            tool_use_id=_text,
            content=_text_or(_each(_by_type(_SHOWN))),
            is_error=_flag,
            cache_control=_CACHE,
        ),
        "thinking": _fields(type=_text, thinking=_text, signature=_text),
        "redacted_thinking": _fields(type=_text, data=_text),
    }
)
_TEXT_ONLY = _text_or(_each(_by_type({"text": _TEXT_BLOCK})))
_ANY_MESSAGE = _fields(role=_one_of("user", "assistant", "system"), content=_text_or(_each(_BLOCK)))


def _message(v: Any, path: str, s: Seen) -> None:
    _ANY_MESSAGE(v, path, s)
    if v.get("role") == "system":
        _TEXT_ONLY(v.get("content"), _at(path, "content"), Seen())


_TOOL_COMMON: dict[str, Check] = {
    "type": _or_null(_text),
    "name": _text,
    "cache_control": _CACHE,
    "strict": _flag,
    "input_examples": _each(_free),
    "allowed_callers": _each(_one_of("direct")),
}
_CUSTOM_TOOL = _fields(
    **_TOOL_COMMON,
    description=_text,
    input_schema=_free,
    eager_input_streaming=_or_null(_flag),
)
_CLIENT_TOOL = _fields(**_TOOL_COMMON)
_TOOL = _by_type(
    {
        "custom": _CUSTOM_TOOL,
        # the vendor writes the schema, the cell runs the tool
        "bash_20250124": _CLIENT_TOOL,
        "memory_20250818": _CLIENT_TOOL,
        "text_editor_20250728": _fields(**_TOOL_COMMON, max_characters=_or_null(_number)),
    },
    default="custom",
)
_REQUEST = _fields(
    model=_text,
    max_tokens=_number,
    messages=_each(_message),
    system=_TEXT_ONLY,
    tools=_each(_TOOL),
    tool_choice=_fields(
        type=_one_of("auto", "any", "tool", "none"), name=_text, disable_parallel_tool_use=_flag
    ),
    thinking=_fields(
        type=_one_of("enabled", "disabled", "adaptive", "between_tools"),
        budget_tokens=_number,
        display=_or_null(_one_of("summarized", "omitted")),
    ),
    output_config=_fields(
        effort=_or_null(_text),
        format=_or_null(_fields(type=_one_of("json_schema"), schema=_free)),
    ),
    cache_control=_CACHE,
    metadata=_fields(user_id=_or_null(_text)),
    stop_sequences=_each(_text),
    stream=_flag,
    temperature=_number,
    top_p=_number,
    top_k=_number,
)


# ── the way in ───────────────────────────────────────────────────────────────


def _pairs(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    out = dict(pairs)
    if len(out) != len(pairs):
        raise Refused("the body: a field is there twice")
    return out


def _constant(_name: str) -> NoReturn:
    raise Refused("the body: NaN and Infinity are not JSON")


def _too_deep(value: Any) -> bool:
    level = [value]
    for _ in range(MAX_DEPTH):
        level = [
            x
            for v in level
            if isinstance(v, (dict, list))
            for x in (v.values() if isinstance(v, dict) else v)
        ]
        if not level:
            return False
    return True


def parse(raw: bytes) -> dict[str, Any]:
    """`raw` as one JSON object; refuses what two parsers could read in two ways."""
    try:
        got = json.loads(raw.decode("utf-8"), object_pairs_hook=_pairs, parse_constant=_constant)
    except RecursionError:
        raise Refused("the body: nested too deep") from None
    except ValueError:  # not UTF-8, not JSON, or a number of absurd length
        raise Refused("the body: not JSON") from None
    if not isinstance(got, dict):
        raise Refused("the body: not a JSON object")
    if _too_deep(got):
        raise Refused("the body: nested too deep")
    return got


def _estimate(body: str, seen: Seen) -> int:
    """More tokens than this body normally costs: ASCII at 2 characters each, the rest at 1 byte."""
    ascii_chars = len(body.encode("ascii", "ignore"))
    other = len(body.encode()) - ascii_chars
    return (ascii_chars - seen.media_bytes) // 2 + other + seen.images * IMAGE_TOKENS


def vet(raw: bytes, *, count: bool = False) -> Request:
    """Check one request; `count` is the token-counting call, which has no `max_tokens`."""
    req = parse(raw)
    seen = Seen()
    _REQUEST(req, "", seen)
    for key in ("model", "messages"):
        if key not in req:
            _no(key, "is missing")
    limit = req.get("max_tokens", 0 if count else None)
    if not isinstance(limit, int) or not (0 if count else 1) <= limit <= MAX_TOKENS:
        _no("max_tokens", f"must be a whole number from 1 to {MAX_TOKENS}")
    try:
        body = json.dumps(req, ensure_ascii=False, separators=(",", ":"), allow_nan=False)
        sent = body.encode()
    except ValueError:  # 1e999 reads as infinity; half a surrogate pair has no UTF-8
        raise Refused("the body: a value that JSON cannot carry") from None
    return Request(
        sent, req["model"], limit, req.get("stream", False), _estimate(body, seen), seen.pdf
    )


def betas(values: list[str]) -> str:
    """The `anthropic-beta` header to send for the header lines the cell sent ('' = none)."""
    got = [b.strip() for line in values for b in line.split(",") if b.strip()]
    for b in got:
        if b not in BETAS:
            _no("anthropic-beta", f"{_name(b)} is not allowed in a cell")
    return ",".join(dict.fromkeys(got))
