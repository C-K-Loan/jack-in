"""The fake engine of the single-file build: `python3 cct.pyz _fake-engine`, `--engine dummy` there.

It calls no model, reads no account and opens no socket. It paints a Claude-shaped prompt,
appends what is typed to a Claude-shaped transcript and answers with an echo, which is enough
for `cct` to spawn, message and stop it. Its transcripts live under cct's own state folder
(`--home`), never in Claude Code's: a fake conversation must not appear in the user's history.
A checkout keeps using `test/dummy-engine/`. Stdlib only.
"""

from __future__ import annotations

import json
import os
import sys
import time
import uuid
from typing import TYPE_CHECKING

from . import privdirs
from .transcripts import encode

if TYPE_CHECKING:
    from collections.abc import Iterator
    from typing import TextIO

__all__ = ["VERB", "main"]

VERB = "_fake-engine"

_READY = "❯ "  # noqa: RUF001 the dummy engine's ready marker (engines.ENGINES)
_BUSY = "· Cooking… (esc to interrupt)"
_PASTE_ON, _PASTE_OFF = "\x1b[200~", "\x1b[201~"


def _home(argv: list[str]) -> str:
    """The `--home` folder, "" when none was given."""
    return next((v for f, v in zip(argv, argv[1:], strict=False) if f == "--home"), "")


def _session(argv: list[str]) -> tuple[str, bool]:
    """(session id, resumed) from `--session-id ID` or `--resume ID`; other flags are ignored."""
    for flag, value in zip(argv, argv[1:], strict=False):
        if flag in ("--session-id", "--resume"):
            return value, flag == "--resume"
    return str(uuid.uuid4()), False


def _messages(stream: TextIO) -> Iterator[str]:
    """Submitted messages: one per line, a bracketed paste with newlines counting as one."""
    held: list[str] = []
    pasting = False
    for line in stream:
        pasting = pasting or _PASTE_ON in line
        pasting = pasting and _PASTE_OFF not in line
        held.append(line)
        if pasting:
            continue
        text = "".join(held).replace(_PASTE_ON, "").replace(_PASTE_OFF, "")
        held = []
        yield text.replace("\x1b", "").strip()


def main(argv: list[str], stdin: TextIO | None = None, stdout: TextIO | None = None) -> int:
    """Run until the terminal closes. rc 1 when asked to resume a conversation it does not have.

    rc 2 without `--home`: there is no default folder, so it can never write anywhere unasked.
    """
    stdin = sys.stdin if stdin is None else stdin
    out = sys.stdout if stdout is None else stdout
    folder = _home(argv)
    if not folder:
        print("cct fake engine: needs --home DIR", file=out, flush=True)
        return 2
    sid, resumed = _session(argv)
    cwd = os.getcwd()
    transcript = os.path.join(folder, "projects", encode(cwd), sid + ".jsonl")

    def say(text: str) -> None:
        print(text, file=out, flush=True)

    def record(kind: str, **fields: object) -> None:
        stamp = time.strftime("%Y-%m-%dT%H:%M:%S.000Z", time.gmtime())
        row = {"type": kind, "sessionId": sid, "timestamp": stamp, "cwd": cwd, **fields}
        privdirs.makedirs(os.path.dirname(transcript), 0o700)
        with open(transcript, "a", encoding="utf-8") as fh:
            fh.write(json.dumps(row) + "\n")

    if resumed and not os.path.isfile(transcript):
        say(f"No conversation found with session ID: {sid}")
        return 1
    out.write("\x1b[?2004h")  # bracketed paste on, like a real TUI
    say("cct fake engine: no model, no account. It only echoes.")
    record("session-start", resumed=resumed)
    say(_READY)
    for text in _messages(stdin):
        if text.startswith("/rename "):
            title = text[len("/rename ") :].strip()
            record("custom-title", customTitle=title)
            say(f"Renamed to: {title}")
        elif text:
            say(_BUSY)
            record("user", message={"role": "user", "content": text})
            record("assistant", message={"role": "assistant", "content": f"echo: {text}"})
            say(f"● echo: {text}")
        say(_READY)
    return 0
