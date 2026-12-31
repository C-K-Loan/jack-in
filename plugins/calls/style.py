"""How the user wants the call agent to talk: a living file of theirs, else the shipped default.

The user's file is `calls-style.md` in the cct folder (`CCT_DIR`, else `~/.cct`, as for the call
log). It replaces `style.default.md` when it is there. The call agent reads it with `call_style`
and adds the user's feedback with `call_style_add`, which only ever appends a dated line: nothing
here rewrites or deletes a line. The first one starts the user's file as a copy of the default.

Standard library only, and nothing from cct: dash.py loads this file by its path.
"""

from __future__ import annotations

import contextlib
import json
import os
import stat
import tempfile
import time
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from collections.abc import Callable

NAME = "calls-style.md"
DEFAULT = os.path.join(os.path.dirname(os.path.abspath(__file__)), "style.default.md")
HEAD_MAX = 4 * 1024  # bytes of the file's start that go to the model: the user's own rules
TAIL_MAX = 4 * 1024  # and of its end, where the newest lines are
ADDS_MAX = 5  # lines one call may add
LINE_MAX = 300  # characters of one line of feedback
PREFS = "voice-prefs.json"  # the choices made in the dash (dash/voiceprefs.py writes it)
_CHOSEN = "Chosen in the dashboard, unless the user's own lines below say otherwise: "
SENTENCES = {  # tone and length only: never permissions, tools or confirming
    "brief": _CHOSEN
    + "keep spoken answers to one or two sentences, and say more only when asked.\n",
    "detailed": _CHOSEN + "give fuller spoken answers, with reasons and the numbers that matter.\n",
}


def _open(path: str, flags: int) -> tuple[int, int]:
    """(descriptor, size) of a plain file. A pipe or a folder in its place never holds us up."""
    fd = os.open(path, flags | os.O_NONBLOCK)
    st = os.fstat(fd)
    if not stat.S_ISREG(st.st_mode):
        os.close(fd)
        raise OSError(0, "not a plain file", path)
    return fd, st.st_size


def _end(path: str) -> str:
    """The file; of a long one whole lines of its start and its end, with a word on the gap."""
    fd, size = _open(path, os.O_RDONLY)
    with open(fd, "rb") as f:
        if size <= HEAD_MAX + TAIL_MAX:
            return f.read(HEAD_MAX + TAIL_MAX).decode(errors="replace")
        head = f.read(HEAD_MAX)
        f.seek(size - TAIL_MAX)
        tail = f.read(TAIL_MAX)
    head = head[: head.rfind(b"\n") + 1]  # a line that is cut could change its meaning
    tail = tail.partition(b"\n")[2]  # also half a key, which no mask would know
    said = f"[cut: {size - len(head) - len(tail)} bytes are not here]\n"
    return head.decode(errors="replace") + said + tail.decode(errors="replace")


def _chosen(cct_dir: str) -> str:
    """The sentence for the dash's style, or "": no file, or an odd one, says nothing."""
    try:
        fd, _ = _open(os.path.join(cct_dir, PREFS), os.O_RDONLY)
        with open(fd, "rb") as f:
            return SENTENCES.get(json.loads(f.read(1024))["style"], "")
    except (OSError, ValueError, RecursionError, KeyError, TypeError):
        return ""


def load(cct_dir: str) -> dict[str, str]:
    """{"style", "from": "your file"|"default"}, and "problem" when their file cannot be read.

    The dash's choice stands before the user's own lines, as the bundle is cut at its end, but
    after the shipped default (also their file's copy of it): that says "short", and a picked
    "detailed" must not lose to it.
    """
    got = _load(cct_dir)
    said = _chosen(cct_dir)
    shipped = _end(DEFAULT)
    at = len(shipped) if got["style"].startswith(shipped) else 0
    return {**got, "style": got["style"][:at] + said + got["style"][at:]}


def _load(cct_dir: str) -> dict[str, str]:
    try:
        return {"style": _end(os.path.join(cct_dir, NAME)), "from": "your file"}
    except FileNotFoundError:
        return {"style": _end(DEFAULT), "from": "default"}
    except OSError as e:
        why = f"{NAME} cannot be read: {e.strerror}"
        return {"style": _end(DEFAULT), "from": "default", "problem": why}


def text(cfg: Any) -> str:
    """The style for a call's start bundle, masked: `cfg` is cct's Config."""
    from . import feed  # here: dash.py loads this file by its path, without a package

    return feed.mask(load(cfg.cct_dir)["style"])  # others can write the file too


def _start(path: str) -> None:
    """The user's file as a copy of the default, whole or not at all. One that is there stays."""
    if os.path.lexists(path):
        return
    with tempfile.NamedTemporaryFile(dir=os.path.dirname(path), prefix=".calls-style-") as new:
        with open(DEFAULT, "rb") as default:
            new.write(default.read())
        new.flush()
        with contextlib.suppress(FileExistsError):
            os.link(new.name, path)  # never replaces


def _append(path: str, line: str) -> None:
    fd, size = _open(path, os.O_RDWR | os.O_APPEND)
    try:
        if size and os.pread(fd, 1, size - 1) != b"\n":
            line = "\n" + line
        data = line.encode()
        if os.write(fd, data) != len(data):
            raise OSError(0, "only a part was written", path)
    finally:
        os.close(fd)


def add(cct_dir: str, said: str, mask: Callable[[str], str]) -> dict[str, str]:
    """Append one dated line of feedback -> {"added": the line} or {"error": why}."""
    flat = " ".join("".join(c if c.isprintable() else " " for c in said).split())
    if not flat:
        return {"error": "there is nothing to add"}
    if len(flat) > LINE_MAX:
        return {"error": f"too long: one line has at most {LINE_MAX} characters, say it shorter"}
    line = f"- {time.strftime('%Y-%m-%d')}: {mask(flat)}"
    path = os.path.join(cct_dir, NAME)
    try:
        _start(path)
        _append(path, line + "\n")
    except OSError as e:
        return {"error": f"{NAME} cannot be written: {e.strerror}"}
    return {"added": line}


class Style:
    """The style tools of one call."""

    names = ("call_style", "call_style_add")

    def __init__(self, cct_dir: str, mask: Callable[[str], str]) -> None:
        """The user's file is in `cct_dir`; `mask` hides what looks like a key in a new line."""
        self.cct_dir, self.mask = cct_dir, mask
        self.added = 0

    def problem(self, tool: str, args: Any) -> str | None:
        """Why the arguments do not fit the tool, or None."""
        if tool == "call_style":
            return None if args == {} else "call_style takes no arguments"
        if isinstance(args, dict) and set(args) == {"text"} and isinstance(args["text"], str):
            return None
        return "call_style_add takes 'text', a text"

    def run(self, tool: str, args: dict[str, Any]) -> dict[str, str]:
        """Read the style, or add a line to it."""
        if tool == "call_style":
            got = load(self.cct_dir)
            return {**got, "style": self.mask(got["style"])}  # others can write the file too
        if self.added >= ADDS_MAX:
            return {"error": f"this call added {ADDS_MAX} lines already"}
        answer = add(self.cct_dir, args["text"], self.mask)
        self.added += "added" in answer
        return answer
