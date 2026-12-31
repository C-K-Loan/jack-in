"""`cct peek`'s default view: what the agent SAID -- no code, diffs or tool output.

The source per engine is the parser the dashboard chat already uses (`dash/chat.py`, and
`dash/engtx.py` for the engines that keep their own stores), loaded by path: the dash imports
nothing from cct and cct imports the dash never as a package. Only assistant rows are kept,
so tool calls, tool results, patches and reasoning never enter; fenced code blocks inside a
message are replaced by a one-line count. When nothing can be parsed the caller shows the
reason and NOTHING else (never the screen).
"""

from __future__ import annotations

import contextlib
import importlib.util
import os
import re
import sys
from typing import TYPE_CHECKING, Any

from . import transcripts

if TYPE_CHECKING:
    from collections.abc import Iterator
    from types import ModuleType

    from .config import Config

__all__ = ["Prose", "read", "strip_code"]

DEFAULT_LINES = 40
# the tail read grows once when the small one holds few messages (tool output dominates a file)
_CAPS = (2_000_000, 12_000_000)
_WANT = 5
_ALL = 10**9  # parsers return the last n items of every role: keep all of the tail read

_DASH = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "dash")
# claude and codex are located by cct (roll chain, accounts); every other engine by engtx
_TRANSCRIPT_PARSERS = {"claude": "parse_claude", "codex": "parse_codex"}
_STORE_PARSERS = {
    "gemini": "parse_gemini",
    "pi": "parse_pi",
    "qwen": "parse_qwen",
    "goose": "parse_view",
    "aider": "parse_view",
    "vibe": "parse_view",
    "opencode": "parse_view",
}

_FENCE = re.compile(r"^\s*(`{3,}|~{3,})")
_CONTROL = re.compile(r"\x1b\[[0-?]*[ -/]*[@-~]|[\x00-\x08\x0b-\x1f\x7f-\x9f]")


class Prose:
    """What could be read: `messages` (oldest first), the `source` named, else why not."""

    def __init__(self, messages: list[dict[str, str]], source: str = "", reason: str = "") -> None:
        """An empty `reason` means there are messages to show."""
        self.messages = messages
        self.source = source
        self.reason = reason

    def lines(self, limit: int) -> list[str]:
        """The last `limit` lines of the messages, each message headed by its time."""
        out: list[str] = []
        for msg in self.messages:
            out.append(f"● {msg['ts']}")
            out.extend(f"  {ln}" for ln in msg["text"].splitlines() if ln.strip())
        return out[-limit:] if limit > 0 else []


def _clean(s: str) -> str:
    """`s` safe to print: no lone surrogate, no terminal control."""
    return _CONTROL.sub("", s.encode("utf-8", "replace").decode())


def strip_code(text: str) -> str:
    """`text` without its fenced code blocks; each becomes one `[code omitted: N lines]` line.

    A fence closes on the same character at least as long. An unclosed fence (a message cut at
    the parser's cap) swallows the rest: code is never shown because its end is missing.
    """
    out: list[str] = []
    fence = ""
    hidden = 0
    for line in _clean(text).split("\n"):
        hit = _FENCE.match(line)
        if not fence:
            if hit:
                fence, hidden = hit[1], 0
            else:
                out.append(line)
        elif hit and hit[1].startswith(fence) and not line.strip().strip(fence[0]):
            fence = ""
            out.append(f"[code omitted: {hidden} lines]")
        else:
            hidden += 1
    if fence:
        out.append(f"[code omitted: {hidden} lines]")
    return "\n".join(out).strip()


@contextlib.contextmanager
def _dash_path() -> Iterator[None]:
    """`dash/` importable for the call: the parsers import from it by bare name."""
    sys.path.insert(0, _DASH)
    try:
        yield
    finally:
        sys.path.remove(_DASH)


def _load(stem: str) -> ModuleType:
    name = f"_cct_dash_{stem}"
    mod = sys.modules.get(name)
    if mod is None:
        spec = importlib.util.spec_from_file_location(name, os.path.join(_DASH, f"{stem}.py"))
        mod = importlib.util.module_from_spec(spec)  # type: ignore[arg-type]
        with _dash_path():  # both import `srv` and their siblings by bare name
            spec.loader.exec_module(mod)  # type: ignore[union-attr]
        sys.modules[name] = mod
    return mod


def _find(cfg: Config, name: str, m: dict[str, Any], engine: str) -> tuple[str, str]:
    """(path or "", source label) of the engine's conversation."""
    if engine in _TRANSCRIPT_PARSERS:
        label = "claude transcript" if engine == "claude" else "codex rollout"
        return transcripts.locate(cfg, m) or "", label
    with _dash_path():
        engtx = _load("engtx")
        path = engtx.path_for(
            engine,
            str(m.get("uuid") or ""),
            cwd=str(m.get("cwd") or ""),
            name=name,
            # never empty: a shared store (opencode) refuses to open without a row
            row={"name": name, "fleet": str(m.get("fleet") or "")},
        )
    return path or "", f"{engine} session store"


def read(cfg: Config, name: str, m: dict[str, Any], engine: str) -> Prose:  # noqa: PLR0911
    """The agent's own messages, newest last; a private fleet is refused before this."""
    parser_name = _TRANSCRIPT_PARSERS.get(engine) or _STORE_PARSERS.get(engine)
    if not parser_name:
        return Prose([], reason=f"the {engine} engine has no transcript cct can parse")
    if not os.path.isfile(os.path.join(_DASH, "chat.py")):
        return Prose([], reason="this cct install has no dash/ folder to parse transcripts with")
    try:
        path, source = _find(cfg, name, m, engine)
        if not path:
            return Prose([], reason=f"no {source} found for this session (yet)")
        chat = _load("chat")
        parse = getattr(chat, parser_name)
        size = os.path.getsize(path)
        said: list[dict[str, str]] = []
        for cap in _CAPS:
            said = [
                {
                    "ts": _clean(str(i.get("ts") or "?")).replace("\n", " ")[:40],
                    "text": text,
                }
                for i in parse(chat.iter_tail_lines(path, cap), _ALL)
                if i["role"] == "assistant" and (text := strip_code(i["text"]))
            ]
            if len(said) >= _WANT or size <= cap:
                break
    except OSError as e:
        return Prose([], reason=f"the transcript could not be read ({type(e).__name__})")
    except Exception as e:  # noqa: BLE001 -- a foreign file must not take state and health down
        return Prose([], reason=f"the transcript could not be parsed ({type(e).__name__})")
    if not said:
        return Prose([], source, f"no message from the agent in its {source} yet")
    return Prose(said, source)
