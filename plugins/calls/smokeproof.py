"""What proves a test call (`cct calls smoke`, smoke.py): the call log's rows, and the app's words.

Pure functions. The words come from a speech service, so a name counts however it is cut into
words: "C C T dash lanes" is `cct-lanes`. Every reason a function returns is made of fixed text and
the tools' names, never of what was said.
"""

from __future__ import annotations

import json
import re
from typing import TYPE_CHECKING, Any

from . import toolsock

if TYPE_CHECKING:
    from collections.abc import Iterable

Rows = list[dict[str, Any]]
# What the clip says. A name it has proves nothing, and hearing its own words is an echo.
CLIP = (
    "Please test your tools. Run fleet overview. Run C C T, L S. Run a shell command: I D dash U N."
    " And tell me each result."
)
OWN = re.compile(r"please test your tools|and tell me each result", re.IGNORECASE)
NAME_MIN = 3  # letters of a fleet's name that can be told from any other word
NEAR = 12  # words between "id", "user", ... and the user's name
_USER_WORDS = {"id", "un", "user", "username", "shell", "command"}
_DIGITS = "zero one two three four five six seven eight nine ten".split()  # noqa: SIM905
_COUNT = r"(?:no|none|any|\d+)"
_HEADER = re.compile(
    rf"\b(?:{_COUNT} (?:\w+ ){{0,2}}live|live (?:\w+ ){{0,2}}{_COUNT}|adoptable|dormant)\b"
)
_SAYS_NO = re.compile(
    r"call brief first|another conversation has this call|no call is up|test call may not"
    r"|tools (?:do not work|are not set up)|fleet did not answer|could not answer this"
    r"|did not answer in time|too many (?:questions|commands)|unknown tool|permission denied"
    r"|\bi (?:am|was|m) unable\b"
    r"|\bi (?:am not|was not|m not|wasn t) (?:able|allowed|permitted)\b"
    r"|\bi (?:can ?not|can t|could not|couldn t|failed to) (?:\w+ )?"
    r"(?:run|use|access|execute|call|do)\b"
    r"|\bi (?:do not|don t) have (?:\w+ ){0,2}(?:access|tools?|shell|permission)\b"
    r"|\b(?:overview|ls|un|tool|shell|command) (?:\w+ ){0,3}"
    r"(?:failed|refused|denied|errored|an error)\b"
)
_TOOLS = (
    ("fleet_overview", re.compile(r"\boverview\b")),
    ("cct ls", re.compile(r"\bc ?c ?t\b|\bl ?s\b")),
    ("id -un", re.compile(r"\bshell\b|\bi ?d\b|\bcommand\b")),
)


def words(text: str) -> list[str]:
    """The words of a text in small letters, numbers as digits."""
    found = re.findall(r"[a-z0-9]+", text.lower())
    return [str(_DIGITS.index(w)) if w in _DIGITS else w for w in found]


def places(name: str, said: list[str]) -> list[int]:
    """Where whole words of `said`, put together, are the name."""
    want = "".join(words(name))
    out = []
    for i in range(len(said) if want else 0):
        got = ""
        for word in said[i:]:
            got += word
            if len(got) >= len(want):
                break
        if got == want:
            out.append(i)
    return out


def telling(fleets: Iterable[str], others: Iterable[str]) -> list[str]:
    """The fleets whose name only fleet_overview can have given: not the clip, not `others`."""
    clip = words(CLIP)
    known = {"".join(words(o)) for o in others}
    return [
        f
        for f in fleets
        if len(key := "".join(words(f))) >= NAME_MIN and key not in known and not places(f, clip)
    ]


def has_user(user: str, said: list[str]) -> bool:
    """Whether the user's name was said as the answer of `id -un`, not as another name."""
    for at in places(user, said):
        before = said[max(0, at - NEAR) : at]
        if _USER_WORDS & set(before) or "i d" in " ".join(before):
            return True
    return False


def missing(text: str, fleets: Iterable[str], user: str) -> list[str]:
    """The tools whose result the reply does not have."""
    said = words(text)
    there = (
        any(places(f, said) for f in fleets),
        bool(_HEADER.search(" ".join(said))),
        has_user(user, said),
    )
    return [name for (name, _), ok in zip(_TOOLS, there, strict=True) if not ok]


def refusal(text: str) -> str:
    """The tool that did not work by the app's own words, "a tool" when it is not named, or ""."""
    for sentence in re.split(r"[.!?;]\s", text):
        flat = " ".join(words(sentence))
        if _SAYS_NO.search(flat):
            return next((name for name, rx in _TOOLS if rx.search(flat)), "a tool")
    return ""


def rows(path: str, start: int, call_id: str) -> tuple[Rows, Rows]:
    """This call's tool rows in the log from byte `start` on -> (all, those after its start)."""
    every: Rows = []
    begun = None
    with open(path, "rb") as f:
        f.seek(start)
        for ln in f:
            try:
                row = json.loads(ln)
            except ValueError:  # still being written
                continue
            if not isinstance(row, dict) or not call_id or row.get("id") != call_id:
                continue
            if row.get("ev") == "start":
                begun = len(every)
            elif row.get("ev") == "tool" and row.get("tool"):
                every.append(row)
    return every, [] if begun is None else every[begun:]


def tool_error(every: Rows, *, over: bool) -> tuple[str, str] | None:
    """The first tool that answered an error -> (its name, the error), or None.

    "call call_brief first" is none when the brief came right after it: so cct-call-mcp brings the
    brief with the first tool. Until the next row is there (`over`: none will come) it is open.
    """
    for i, row in enumerate(every):
        tool, result = str(row["tool"]), str(row.get("result"))
        if result in ("ok", "started"):
            if row.get("rc"):
                return tool, f"exit {row['rc']}"
            continue
        after = every[i + 1] if i + 1 < len(every) else None
        if result == toolsock.FIRST and (
            (after is None and not over)
            or (after and (after["tool"], after.get("result")) == ("call_brief", "ok"))
        ):
            continue
        return tool, result
    return None


def worked(after: Rows) -> set[str]:
    """What ran without an error after the call's start: fleet_overview, cct ls, id -un."""
    out = set()
    for row in after:
        if row.get("result") != "ok":
            continue
        cmd = str(row.get("cmd"))
        if row["tool"] == "fleet_overview":
            out.add("fleet_overview")
        elif row["tool"] == "cct" and cmd.startswith("cct ls ") and row.get("rc") == 0:
            out.add("cct ls")
        elif row["tool"] == "shell" and cmd == toolsock.SMOKE_SHELL and row.get("rc") == 0:
            out.add("id -un")
    return out
